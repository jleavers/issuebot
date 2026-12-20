"""Running the session as another account: the one privilege the worker delegates (#75).

With ``agent.run_as`` set, ``claude -p``, every hook, the clone and the post-clone setup run
as that account, a different uid from the worker's, so the worker's code and interpreter,
its environment (``/proc/<pid>/environ``), its home and the state it keeps in a workspace
are out of the session's reach. The worker itself stays unprivileged: in the image ``sudo``
carries exactly one rule -- ``issuebot ALL=(%agents) NOPASSWD: ALL`` since #121, so the worker
may become any session account and nobody else -- and the binary is executable by the worker's
group alone, so the account the session runs as cannot invoke it at all. That the rule names a
*group* is what lets a caller pass an account it worked out at runtime: anything outside the
pool is refused by sudo itself rather than by the caller.

sudo's environment policy never shapes what the session sees. The worker serialises the
environment it built (``agent_environment`` plus the workspace's ``.issuebot/env``) into an
anonymous file (``anonymous_fd``), passes that one descriptor across the uid change, and the
``exec`` verb of this module -- run by the worker's own interpreter, root-owned in the image
-- installs it whole and execs the command. ``HOME``, ``USER`` and ``LOGNAME`` are the target
account's; everything else is exactly what the worker built. ``python -m
issuebot.agent.runas`` is the module's other face, and it has four verbs: ``exec``,
``kill`` (the agent's process group, since the worker's uid may not signal it), ``remove``
(the agent's files under a workspace, which the worker's uid may not unlink) and ``sweep``
(what a prior session left in the account's home for the next one to load or to run: the config
under ``~/.claude``, #101, the shell start-up files every ``bash -lc`` hook sources, #137, the
config a tool reads there, #151, the directory ``gh`` runs its extensions from, #186, and the
steering keys inside ``gh``'s ``hosts.yml``, the one file that is edited rather than removed
because it is also credential state, #190).
"""

import argparse
import contextlib
import errno
import json
import os
import pwd
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

import yaml

MODULE = "issuebot.agent.runas"
# A uid change is quick; past this sudo is treated as wedged rather than waited for.
SUDO_TIMEOUT_S = 10
# Removing a workspace as the agent walks a tree the agent wrote, node_modules included.
REMOVE_TIMEOUT_S = 120

# The directory inside the home that the config sweep below walks. Named once, because the
# sweep is aimed at the *home* (#137) and reaches this from it.
CLAUDE_HOME_DIR = ".claude"

# The entries under the session account's ``~/.claude`` that a later ``claude -p`` loads as
# instructions or behaviour, and that a session must therefore not leave behind for the next
# one at the same uid (#101). Each account keeps the image's own ``0700`` home and nothing is
# mounted over it (#142); with a single session account that home is shared by every session in
# the container, across every repository, and with a pool (#121) the sharing is with the next
# session bound to that account rather than with the ones running beside it. Either way, a
# slash command, skill, rule, subagent, workflow, plugin, output style, memory file or
# settings a hostile issue plants would otherwise be read by an unrelated session next week.
# ``setting_sources`` does not stand in for this: since #107 it is always passed and defaults
# to ``[user]``, which is the very source most of these surfaces belong to
# -- ``settings.json``, ``CLAUDE.md``, ``rules``, ``skills``, ``commands`` and ``agents`` -- while
# ``plugins``, ``output-styles``, ``workflows`` and ``agent-memory`` are not in that flag's table
# at all. The whole list is swept regardless: the flag is a workflow's choice and the sweep is
# the worker's. Auto memory (``projects/<project>/memory/``) is read
# whatever the flag says and keyed by repository, so a session working one issue seeds every
# later session on the same repository; it is swept below by ``CLAUDE_HOME_MEMORY_DIR`` and
# never written in the first place, since ``FIXED_ENVIRONMENT`` (``runner.py``) sets
# ``CLAUDE_CODE_DISABLE_AUTO_MEMORY=1``. The credential (``.credentials.json``) and claude's own
# per-session runtime state
# (``projects/<project>/*.jsonl``/``sessions``/``shell-snapshots``/... -- transcripts, not
# instructions) are deliberately absent, and for the reason the list itself gives: neither is a
# surface a later ``claude -p`` loads as instructions or behaviour, so removing them would close
# no channel while costing something real. A credential file authenticates the next session
# rather than steering it, and ``claude`` rotates the refresh token inside it as it goes, so a
# sweep would break a login an account does hold; wiping live runtime would break a concurrent
# session's ``--resume``. A container session authenticates from the environment instead (#142),
# which is why its home usually holds no such file at all. A denylist, not an
# allowlist: everything it does not name is left alone, and a new claude config location has
# to be added here by hand, which is the residual accepted over a whole-home allowlist that
# would fail the other way, by wiping a runtime directory claude adds.
CLAUDE_HOME_SWEEP: tuple[str, ...] = (
    "CLAUDE.md",
    "rules",
    "skills",
    "commands",
    "agents",
    "workflows",
    "agent-memory",
    "plugins",
    "output-styles",
    "settings.json",
    "settings.local.json",
)
# Auto memory sits beside the transcripts it must not take with it: ``projects/<project>/`` holds
# the session ``.jsonl`` files (kept) and a ``memory/`` directory (swept). Named as the two path
# components rather than a glob, so the sweep walks ``projects`` itself and can refuse to follow
# a symlink at either level.
CLAUDE_HOME_MEMORY_DIR: tuple[str, str] = ("projects", "memory")

# The other half of the same class, and the reason the sweep is aimed at the home rather than
# at ``.claude`` inside it (#137): the account's own shell start-up files. Every hook issuebot
# runs is ``bash -lc`` (``WorkspaceManager.hook_shell``), a login shell, which sources
# ``/etc/profile`` and then the first of ``~/.bash_profile``, ``~/.bash_login`` and
# ``~/.profile`` that exists, runs ``~/.bash_logout`` on the way out, and reaches ``~/.bashrc``
# through whichever of those Debian's own copies source; ``claude`` takes a shell snapshot for
# the session's Bash tool the same way. The home is the account's and writable by it -- only
# ``.claude`` inside it is created by the image -- so a session that writes one of these leaves
# a script the next session's hooks run at the same uid, for the container's lifetime. Swept
# beside the ``.claude`` surfaces above and on the same schedule, which is what closes it
# whatever a later ``claude`` or a target repository's hooks read. Since #179 a workspace's
# ``.issuebot/env`` cannot name such a file through the environment either (``SHELL_ENV_NAMES``,
# ``runner.py``): ``BASH_ENV`` is this list's channel in variable form, and sweeping the files
# while leaving the variable would make the guarantee conditional on a name nothing checked.
# Removing them costs nothing an account nobody logs into needs: ``PATH`` for a login shell
# comes from ``/etc/profile`` and ``/etc/profile.d`` (root's, and where the image puts node and
# the PostgreSQL binaries), and the copies ``useradd`` took from ``/etc/skel`` set a prompt and
# some aliases for an interactive session that never happens here. That is also why the sweep
# is only ever pointed at a session account's home: on the host route (``agent.run_as`` unset)
# nothing is swept at all, because that home is the operator's own.
# ``.bash_aliases`` and the like are deliberately absent: nothing reads them but a ``.bashrc``
# that sources them, and ``.bashrc`` is on the list, so naming what the shells themselves read
# keeps this to something a reader can check against ``bash(1)``.
SHELL_STARTUP_SWEEP: tuple[str, ...] = (
    ".bash_profile",
    ".bash_login",
    ".profile",
    ".bashrc",
    ".bash_logout",
)

# The same class again, one tool further out (#151, #173): the config files a *tool* the session
# runs reads out of the account's home, each of which can name a command to execute -- or, in
# ``gh``'s case, re-point where the tool sends its credentials. Not shell start-up files, which
# is why they are a list of their own rather than entries in the one above, but the same
# residual -- a file the account may write, in a home the container keeps for its lifetime,
# read by the next session at that uid -- and so the same sweep.
#   ``.gitconfig`` and ``.config/git/config``: every session runs ``git`` as the account, and
#   user-level git config names commands (``core.pager``, ``core.editor``, ``core.fsmonitor``,
#   ``credential.helper``, ``[alias] x = !sh -c ...``, ``diff.<driver>.textconv``). Both
#   spellings, because git reads both: ``$XDG_CONFIG_HOME/git/config`` first -- which is
#   ``~/.config/git/config`` here, since ``XDG_CONFIG_HOME`` is not in ``PASSTHROUGH_NAMES``
#   and so is not inherited from the worker's environment, and since #171 a workspace's
#   ``.issuebot/env`` cannot set it either (``TOOL_CONFIG_ENV_NAMES``, ``runner.py``): the two
#   halves are what make this a guarantee rather than a default -- and then ``~/.gitconfig``.
#   Sweeping one and not the other would leave the channel open at the name git looks at first.
#   ``.ssh/config``: ``ProxyCommand``, ``LocalCommand`` and ``Match exec`` run a shell command
#   for a matching host. issuebot's own clone is HTTPS through ``gh`` and the default image
#   installs no ssh client, so nothing issuebot does reads it today; a target repository's hook
#   or a submodule URL in an image built ``FROM`` this one can, and a name on this list costs
#   nothing where the file does not exist.
#   ``.config/gh/config.yml``: ``gh``'s own configuration, added by #173 (spec
#   ``2026-09-22-session-gh-config-design.md``; the decision it reverses is under Residuals in
#   #151's own, ``2026-09-18-session-tool-config-design.md``, marked superseded there). #151
#   left it off on the ground that its command-bearing key is
#   ``aliases:``, which runs a shell command (``gh pwn`` -> ``GH-ALIAS-RAN``) but cannot shadow
#   a core command (``gh issue`` still runs the built-in with an ``issue:`` alias in place), so
#   a plant fires only if a later session happens to invoke the invented subcommand name it
#   chose -- narrower than git's ``core.pager``, which fires on an ordinary command. That
#   reasoning held for ``aliases:`` and does not hold for the file. ``http_unix_socket``, one
#   of the sixteen keys ``gh config list`` prints, re-points ``gh``'s HTTP transport at a
#   unix socket the planting session names, and it *does* fire on an ordinary core command:
#   measured, ``gh api user`` handed the socket ``Authorization: token <GH_TOKEN>`` and took a
#   forged ``{"login": "forged"}`` back, and so did ``gh repo clone`` -- which is the worker's
#   own clone of the target repository, run at the session's uid under ``agent.run_as``, so the
#   plant reaches issuebot's own work and not only a later session's. (Not the adapter's
#   ``own_login()`` and so not #77's provenance rule: ``GhRunner`` spawns ``gh`` from the worker
#   process with the worker's own ``HOME``, which no session can write.) A unix socket is not a
#   network route, so #126's ``internal`` networks and the egress allow-list never see it.
#   Its other command-bearing keys are answered by the environment, which ``.issuebot/env``
#   cannot override: ``pager`` by ``GH_PAGER=cat`` and ``prompt`` by ``GH_PROMPT_DISABLED=1``
#   (``FIXED_ENVIRONMENT``, protected), ``editor`` and ``browser`` by the ``GH_`` prefix of
#   ``TOOL_CONFIG_ENV_PREFIXES`` (#171).
# No deployment has a reason to leave any of them in a session account's home, which is what
# makes this a sweep rather than a residual: the session's commit identity comes from the
# ``GIT_AUTHOR_*``/``GIT_COMMITTER_*`` variables (``PASSTHROUGH_PREFIXES``), the workspace's
# ``safe.directory`` entry is the image's ``--system`` one, and the post-clone setup's
# credential helper is ``git config --local`` inside the clone. A deployment that does want
# global git config for its sessions has ``/etc/gitconfig``, which is root's and outside the
# session's privilege domain, in the image or in one built ``FROM`` it.
# ``gh`` has no system-wide file to answer with, and needs none: it runs perfectly well with
# no ``config.yml`` at all -- measured, an empty home gets none from ``gh --version``,
# ``gh config get`` or ``gh api``, though each does leave a ``~/.local/state/gh/device-id``,
# which is state rather than config and which the sweep names nowhere -- and it writes one when
# it next has config of its own to write, which its ``hosts.yml`` migration is one occasion of.
# So a hook's ``gh config set`` reaches the rest of its own shell and the sweep costs the
# account nothing it cannot ask for again. What a hook may hand the *session* is the question
# #171 settled for the same tools' environment variables, and the answer is the same here: not
# through a surface the session can write.
# A denylist like the two above: named paths, and everything else in the home is left alone.
# ``hosts.yml`` beside this list's fourth entry is the invariant #151 pinned and this change
# keeps -- it is credential state, which authenticates the next session rather than steering
# it, the same line ``.claude/.credentials.json`` sits on. It is not inert, and #173's spec
# named the residual rather than leaving it to be found: ``gh config set -h <host>`` writes
# there, and the ``api_host`` it can carry re-points ``gh api`` on an ordinary command with no
# ``config.yml`` in sight (measured; filed as #190). What keeps it off *this* list is that the
# acceptance bar for this change is precisely that ``hosts.yml`` survives -- so it is kept as a
# file and edited key-wise instead, which is ``GH_HOSTS_STEERING_KEYS`` below. That the channel
# was also the weaker of the two is why it could wait for its own change: it is an ordinary
# HTTPS request to a name, so #126's ``internal`` networks and the allow-listing proxy do see
# it, where a unix socket is not a route at all.
# Each is the sequence of its path components, because every one of them is nested and the
# sweep walks rather than follows -- ``.ssh``, ``.config`` or ``.config/gh`` replaced with a
# symlink is unlinked as the plant it is, not stepped through to whatever it points at.
# The clone's *own* ``.git/config`` is the other side of that same line and is deliberately not
# swept (#180, spec ``2026-09-22-clone-reuse-residual-design.md``): it is the session's file in
# a workspace that belongs to one issue, the unit of that channel is the clone rather than the
# file, and not reusing the workspace is the only thing that would close it. This list is about
# the *home*, which is shared with sessions working other issues; that one is not.
TOOL_CONFIG_SWEEP: tuple[tuple[str, ...], ...] = (
    (".gitconfig",),
    (".config", "git", "config"),
    (".ssh", "config"),
    (".config", "gh", "config.yml"),
)

# The one file the sweep *edits* instead of removing, and the one place it looks inside a file
# at all (#190). ``~/.config/gh/hosts.yml`` is credential state: it holds the ``oauth_token``
# that authenticates the next session's ``gh`` where that session has one, so #151 pinned it as
# a survivor and #173 kept it -- taking it would cost every deployment more than any channel in
# it does. But it is not *only* credential state. ``gh config set -h <host> <key> <value>``
# writes into this file rather than into the ``config.yml`` #173 sweeps, and one of the keys it
# can carry re-points ``gh`` on an ordinary core command.
#   Measured against ``gh version 2.100.0``, in the post-#173 state with no ``config.yml``
#   anywhere: ``api_host: 127.0.0.1`` sends ``gh api``, ``gh issue list``, ``gh pr list`` and
#   ``gh repo clone`` to the host the planting session named. That last one is issuebot's own
#   (``WorkspaceManager._run_argv``, through ``RunAs``), so the previous session's leavings
#   break the next session's workspace clone.
# What the channel cannot do bounds how much this matters, and all of it was measured rather
# than argued: ``gh`` sends no ``Authorization`` header to a substituted host -- neither the
# environment's ``GH_TOKEN`` nor the file's own ``oauth_token``, which ``gh help config`` states
# outright ("this is not a security boundary and requests to the canonical host will remain
# authenticated") -- a self-signed certificate is refused, so forging an answer needs a CA in
# the *system* trust store, which is root's; and #126's proxy refuses a name off its allow-list
# (``egress_denied``, ``Forbidden`` at the client) while an on-list name completes. So what
# survives is availability, not confidentiality: a plant needing no network at all that breaks
# every core ``gh`` command of the next session bound to that account.
# A key-level edit rather than a path-level entry, because the file has to keep working. What
# makes it bounded is that the keys this position carries are enumerable: ``gh config`` manages
# a fixed set and ``gh config --help`` advertises it, and what ``hosts.yml`` can carry is that
# set. Measured by asking ``gh config set -h <host> <key> <value>`` for each of the sixteen with
# a value that key accepts -- which is most of the measurement, and the easy thing to get wrong:
# ``gh config set`` validates the enum-valued keys, so a probe that passes a placeholder is
# refused for eleven of the sixteen and reports only five free-form ones. Fourteen of the
# sixteen land here, and the two that do not are the ones that say what the list is really over.
# So the list is ``gh``'s own configuration surface, removed whole from a file that also holds
# credentials, and what survives is what ``gh config`` does not manage: ``oauth_token``, ``user``
# and the ``users:`` subtree. That is the shape of the decision -- the sweep does not judge which
# keys are dangerous, it declines to let a session leave *configuration* in a credential file --
# and it is why the list can be a denylist without being a guess.
#   ``api_host`` is what #190 was opened about, and the only one of the sixteen that is *only*
#   reachable from here: at top level it is inert. A planted value sends ``gh api``,
#   ``gh issue list``, ``gh pr list`` and ``gh repo clone`` -- issuebot's own, for the next
#   session's workspace -- to the host the planting session named.
#   ``git_protocol`` is the other one measured live from this position, and the one that shows
#   why the list is the whole surface rather than a hand-picked pair: set to ``ssh`` it reads
#   back ahead of the hostname-less lookup, ``gh auth status`` reports ``Git operations protocol:
#   ssh``, and ``gh repo clone`` then fails outright with ``cannot run ssh: No such file or
#   directory``, since the image installs no ssh client.
#   ``http_unix_socket``, ``pager``, ``editor`` and ``browser`` are measured *inert* in this
#   position -- the same values at top level do fire, so it is where the key sits and not the
#   test -- and of the remaining ten, eight are cosmetic or, like ``prompt``, documented as
#   global, ``expiring_credentials`` is live here but out of a session's reach, and
#   ``refresh_log_path`` names a file ``gh`` writes but is not read from here by the code that
#   writes it (both below). They
#   are removed all the same: naming a key that does nothing costs nothing, where leaving one out
#   costs the channel back if a later ``gh`` starts honouring it from here.
#   ``clipboard`` is the fourteenth, added by ``gh`` 2.101.0 (2026-09-15) and found by the CI
#   step below on its first execution (#231). It is the one key whose arrival separates the two
#   halves of the sentence above, so what it is doing in a list defined by ``gh config set -h``
#   is worth stating rather than assuming: **``gh config set -h github.com clipboard <value>`` is
#   refused outright** -- ``--host cannot be used when setting clipboard`` -- and until
#   ``refresh_log_path`` (below) it was the only key ``gh``'s own writer declined to put here. It
#   is named all the same,
#   because the list is over what this file can *carry* and ``gh`` resolves out of it, not over
#   what ``gh config set`` is willing to write into it. Measured on 2.101.0, planted by hand
#   under ``github.com`` as a session leaving residue writes it anyway -- the sweep exists for
#   the session that writes YAML, not for the one that politely asks ``gh`` -- ``gh config get -h
#   github.com clipboard`` reads the planted value back where ``gh config get clipboard`` reads
#   the default. The host entry out-ranks the hostname-less lookup, which is ``git_protocol``'s
#   shape exactly, and it is that resolution and not the writer that makes a key steer ``gh``.
#   (``gh config list -h github.com`` reports the default for it instead, so ``gh``'s own two
#   read paths disagree here; the resolving one is the one a planted value reaches.) What it
#   steers is small -- a ``{enabled | disabled}`` toggle over copying one-time OAuth device codes
#   to the clipboard, not a program name like ``editor``, ``pager`` or ``browser``, and the image
#   carries no clipboard utility for it to reach -- so this is the "naming a key that does
#   nothing costs nothing" case above rather than a second ``api_host``. It is named for the
#   second half of that clause: a key ``gh`` already resolves host-level, left out because its
#   current effect is small, is the channel back the moment that effect is not.
#   ``expiring_credentials`` is the fifteenth, added by ``gh`` 2.103.0 (2026-10-21) with its
#   auto-refreshing OAuth tokens, and found by the same CI step on the first build after the
#   release. It is the simple case again: ``gh config set -h github.com expiring_credentials
#   enabled`` writes it under the host, and ``gh config get -h`` reads it back ahead of the
#   hostname-less default (``disabled``, then). Measured on 2.103.2, it is also *live* from this
#   position, which ``clipboard`` was never measured to be: planted under ``github.com``, it
#   turns an interactive ``gh auth login`` into an expiring-token login -- ``You asked for an
#   expiring token`` -- where without it the same command only suggests ``--expiring``. 2.108.0
#   (2026-12-16) flipped that default to ``enabled``: ``gh auth login`` now asks for an expiring
#   token unless told otherwise and offers ``--no-expiring``, so on a current ``gh`` it is a
#   planted ``disabled`` that changes what the command asks for. That much is read from
#   2.108.0's source and help, not re-measured; the command and its reach are the same. What it
#   steers is which kind of token that one command asks for: a preference, not a credential, and
#   not a command a session can complete, since ``gh auth login`` refuses outright while
#   ``GH_TOKEN`` is set and a session's ``gh`` holds it. So it is named for the same clause as
#   ``clipboard``, and not for its current reach.
#   ``refresh_log_path`` is the sixteenth, added by ``gh`` 2.107.0 (2026-12-10) and found by the
#   same CI step on the first build to install a ``gh`` that carried it (2.108.0). It names a
#   file, or a directory to hold ``refresh.log`` in, that ``gh`` appends a JSON line to for each
#   step of an expiring token's refresh: opt-in, created ``0600``, and by its source's own account
#   never holding a token or an account name. It is the ``clipboard`` case rather than the
#   ``expiring_credentials`` one: ``gh`` declares it global-only, so ``gh config set -h`` refuses
#   it (``--host cannot be used when setting refresh_log_path``), and it is named for what ``gh``
#   reads back -- ``gh config get -h github.com refresh_log_path`` resolves a planted host entry
#   ahead of the hostname-less lookup, which the CI step's plant proves on every pull request.
#   What a path *would* steer is more than ``clipboard``'s toggle -- a file ``gh`` opens for
#   append as whichever account runs it -- but by 2.108.0's source, not measured live, it is out
#   of reach from here three ways over: the log's writer takes the path from
#   ``GH_REFRESH_LOG_PATH`` or the bare top-level key and never asks the host entry; the top
#   level is the ``config.yml`` ``TOOL_CONFIG_SWEEP`` removes whole, and the environment is the
#   one the wrapper builds; and the log is written only around a refresh, which needs an expiring
#   credential in this file where a session's ``gh`` authenticates with ``GH_TOKEN``. So it is
#   named for the same clause again: a key ``gh`` resolves from this file, left out because the
#   one reader that matters ignores it today, is the channel back the release that reader changes.
# What the live channel cannot do bounds how much of this is urgent, and all of it was measured:
# ``gh`` sends no ``Authorization`` header to a substituted host (from ``GH_TOKEN`` or from the
# file's own ``oauth_token``; ``gh help config`` says so outright), a self-signed certificate is
# refused so forging an answer needs a CA in root's trust store, and #126's proxy refuses a name
# off its allow-list while an on-list one completes. So what survives is availability, not
# confidentiality, and it needs no network at all.
# None of the sixteen is credential state, so removing them cannot touch what the file is kept
# for; dropping ``git_protocol`` leaves ``gh``'s own ``https`` default, which is what issuebot
# clones and pushes over (the post-clone setup's credential helper is a token, not a key).
# A denylist rather than a keep-list of the credential keys, unlike ``--strict-mcp-config``'s
# "name what survives", because the two failures are not symmetrical: a key a future ``gh`` adds
# and this list misses costs the bounded channel above, where a keep-list that stripped a
# credential key a future ``gh`` adds would break authentication for every session in the
# deployment. The asymmetry is covered by proving the set rather than asserting it -- the CI
# ``docker`` job reads the image's own ``gh config --help`` and fails when it advertises a key
# this list does not name, so a release that adds one fails a pull request rather than a session.
# That is not hypothetical any more: it is exactly how ``clipboard`` arrived (#231), on the first
# execution the step ever had, ``expiring_credentials`` after it and ``refresh_log_path`` after
# that, and the job names the key and the two files to change. 2.103.0 is the other half of the
# asymmetry too: the same release added ``refreshable_oauth_token``, the entry in this file its
# source says an expiring credential is kept in beside ``oauth_token`` -- a credential key a
# keep-list would have stripped from every account that logged in with ``--expiring``, and that
# this list, naming only configuration, never touches.
GH_HOSTS_FILE: tuple[str, ...] = (".config", "gh", "hosts.yml")
GH_HOSTS_STEERING_KEYS: frozenset[str] = frozenset(
    {
        "api_host",
        "git_protocol",
        "editor",
        "prompt",
        "prefer_editor_prompt",
        "expiring_credentials",
        "refresh_log_path",
        "pager",
        "http_unix_socket",
        "browser",
        "clipboard",
        "color_labels",
        "accessible_colors",
        "accessible_prompter",
        "spinner",
        "telemetry",
    }
)
# What the sweep will read of that file before deciding it is not the small credential document
# it is editing. ``gh`` writes a handful of lines per host; this is four orders of magnitude of
# headroom, and the bound is the point (#110's rule at the one seam that parses a file the
# session can grow). Past it the file is left exactly as it is: a sweep that cannot understand
# a credential file must not rewrite it, and an unparsed ``hosts.yml`` this large is not one
# ``gh`` is authenticating from either.
GH_HOSTS_LIMIT = 256 * 1024
# How deep a value under a host may nest before the sweep drops the key holding it. ``gh`` writes
# this file three levels deep at the most -- ``host -> users -> <name> -> key`` -- so nothing it
# puts here comes close, and nothing credential does: ``oauth_token`` and ``user`` are scalars
# and ``users:`` is two mappings. The bound exists because PyYAML recurses per nesting level in
# both directions, and a few hundred bytes of brackets is enough to make the *dump* raise: a
# document the sweep can read and cannot write back is one where the plant beside it would
# survive. Dropping the over-deep key instead keeps the edit possible, and costs a session
# nothing it could not have written as a scalar.
GH_HOSTS_MAX_DEPTH = 8
# The same home again, and the same class of residual, but an *executable* rather than a
# setting (#186): the directory ``gh`` dispatches its extensions from. ``gh extension install``
# puts a program under ``~/.local/share/gh/extensions/gh-<name>/`` and ``gh <name>`` runs it --
# and, measured on this image's ``gh`` (2.100.0), the install step is not part of the channel:
# a directory and an executable file written by hand are dispatched just the same, with no
# manifest, no registry entry and no network. A list of its own rather than a fifth entry in
# ``TOOL_CONFIG_SWEEP`` because the two are checked against different things and answer
# differently: that one names config a tool *reads*, checkable against ``git-config(1)`` and
# ``ssh_config(5)``, where this is a program the session *wrote*, checkable against
# ``gh extension``'s own layout, and unlike git and ssh there is no root-owned location that
# serves the same purpose (below).
#   The channel has the narrow shape #151 measured for ``gh``'s ``aliases:`` and not the one
#   that settled it: an extension cannot shadow a core command (``gh issue`` still ran the
#   built-in with a ``gh-issue`` extension in place) and no ordinary ``gh`` command touches the
#   directory, so a plant on an invented name fires only if some later session happens to
#   invoke that name. What makes it a sweep anyway is the other half, which the narrow reading
#   misses: where a deployment *has* installed an extension, a session can overwrite the
#   executable in place, and then the plant fires on the ordinary command that deployment's
#   sessions already run. So the deployment with a reason not to sweep is the one where the
#   channel is widest, and sweeping leaves it an ``unknown command`` rather than someone
#   else's program.
#   What a deployment does instead: an extension is an executable that ``gh`` hands its argv and
#   its own environment to -- no credential is injected, measured with ``GH_TOKEN`` unset -- so
#   the same program installed root-owned on the session's ``PATH``, in an image built ``FROM``
#   this one, does the same work under its own name. That is the ``/etc/gitconfig`` answer of
#   #151 and #137 in the only spelling ``gh`` leaves: ``gh`` dispatches from this directory
#   alone, not from ``PATH`` (``gh-pathpwn`` on ``PATH`` was an ``unknown command``) and not
#   from ``GH_CONFIG_DIR``. What is lost is the ``gh `` prefix, and nothing else.
#   The cost is stated plainly rather than argued away: the sweep runs before every turn and
#   before every login shell, so an extension an ``after_create`` hook installs is gone before
#   turn 1, and one a session installs for itself is gone at the next turn.
# Directory-specific, like every entry above: ``extensions`` and not ``~/.local/share/gh``,
# which is the tool's data directory, and certainly not ``~/.local/share`` or ``~/.local``,
# which are every tool's -- ``~/.local/state/gh`` sits beside it holding ``gh``'s own state and
# is a survivor the tests pin. Walked component by component like the nested entries above, so
# a session that replaces any of the four with a symlink has the link unlinked rather than the
# tree it points at swept.
#   The other half of the guarantee is the environment, and it holds for the same reason the one
#   above does: ``gh`` dispatches from ``$XDG_DATA_HOME/gh/extensions`` when that name is set
#   (measured), so a sweep of the default path alone would be a default rather than a guarantee.
#   ``XDG_DATA_HOME`` is in neither ``PASSTHROUGH_NAMES``, so it is not inherited from the
#   worker, nor -- since #191, the environment spelling of this sweep as #171 is of #151 --
#   settable from ``.issuebot/env``, where it is refused as a protected name. That is
#   ``XDG_CONFIG_HOME``'s standing for ``TOOL_CONFIG_SWEEP``'s git half, and the two lists carry
#   the same weight. What neither bounds is a session exporting the name in its *own* shell for
#   its *own* ``gh``, which needs no extension directory to be a session running its own code.
TOOL_EXTENSION_SWEEP: tuple[tuple[str, ...], ...] = ((".local", "share", "gh", "extensions"),)


# The fallback descriptor's file, while it briefly has a name. A tmpfs, so the environment
# it carries -- GH_TOKEN, the Anthropic credential, any DSN a ``before_run`` hook wrote --
# stays in memory as the memfd's bytes do, rather than in a disk-backed filesystem's freed
# blocks. A preference only: where there is no writable ``/dev/shm`` the file goes wherever
# ``tempfile`` puts it, which may well be a disk. The fall-through covers opening the file,
# not filling it: a tmpfs that runs out mid-write fails the spawn with the ``OSError`` every
# site catches rather than starting again somewhere else.
SHM_DIR = "/dev/shm"


def anonymous_fd(name: str) -> int:
    """A read-write descriptor on a file no path names, positioned at its start.

    ``memfd_create`` where the interpreter has it and the kernel answers, and otherwise a
    temporary file unlinked before anything is written to it -- which is what made the memfd
    the right choice in the first place: the descriptor is inherited through ``pass_fds`` and
    survives sudo's ``-C``, and with no directory entry nothing else can open the environment
    it holds. A pipe would not do; the writer would block on the buffer if the environment
    ever outgrew it. What the fallback cannot promise is the memfd's other property, that the
    bytes never reach a filesystem: it prefers ``SHM_DIR`` for that and settles for whatever
    ``tempfile`` picks, which may be disk-backed.

    The fallback is not theoretical (#115): ``python-build-standalone``, which is what ``uv``
    installs, configures against a glibc older than the call, so the interpreter a developer
    runs the suite under is regularly one without it while the image's Debian Python has it.
    The attribute is what to ask for, not ``sysconfig``'s ``HAVE_MEMFD_CREATE``: that
    describes the build rather than the runtime, and reads ``0`` on a ``uv`` CPython 3.14.7
    that does define ``os.memfd_create``.

    ``name`` is a label, not a path: it reaches the fallback as a filename prefix, so pass a
    bare identifier. Raises ``OSError``, like ``memfd_create`` itself, so every spawn site
    reports it the way it reports a missing ``claude``.
    """
    create = getattr(os, "memfd_create", None)
    if create is not None:
        # A present call can still fail: an old kernel, a seccomp profile, a sandbox. The
        # fallback needs none of those, so try it rather than failing the spawn.
        with contextlib.suppress(OSError):
            return create(name)
    if os.path.isdir(SHM_DIR) and os.access(SHM_DIR, os.W_OK):
        with contextlib.suppress(OSError):
            return _unlinked_fd(name, SHM_DIR)
    return _unlinked_fd(name, None)


def _unlinked_fd(name: str, directory: str | None) -> int:
    """A descriptor on a temporary file in ``directory``, unlinked before it is written to.

    ``mkstemp`` opens it ``0600`` to this uid, and the unlink follows immediately, so the
    window in which the file has a name is one in which it is empty and unreadable to the
    account the session runs as.
    """
    fd, path = tempfile.mkstemp(prefix=f"{name}-", dir=directory)
    try:
        os.unlink(path)
    except OSError:
        os.close(fd)
        raise
    return fd


class RunAsError(OSError):
    """The delegation cannot be set up: no such account, or sudo cannot run.

    An ``OSError`` so every spawn site's existing ``except OSError`` reports it the way it
    reports a missing ``claude``: in the result, never as a crash.
    """


@dataclass(frozen=True, slots=True)
class Spawn:
    """What to pass to ``create_subprocess_exec``: the wrapped argv, sudo's own environment,
    and the descriptor the helper reads the session's environment from."""

    argv: list[str]
    env: dict[str, str]
    pass_fds: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class RunAs:
    """The account the session runs as, and the sudo that gets there."""

    user: str
    sudo: str = "sudo"

    def account(self) -> pwd.struct_passwd:
        try:
            return pwd.getpwnam(self.user)
        except KeyError:
            raise RunAsError(f"agent.run_as: no account named {self.user!r}") from None

    def environment(self, env: Mapping[str, str]) -> dict[str, str]:
        """``env`` with the identity variables the account's, since the worker's came through."""
        account = self.account()
        merged = dict(env)
        merged["HOME"] = account.pw_dir
        merged["USER"] = self.user
        merged["LOGNAME"] = self.user
        return merged

    @contextlib.contextmanager
    def prepared(self, argv: Sequence[str], env: Mapping[str, str]) -> Iterator[Spawn]:
        """The spawn that runs ``argv`` as the account with exactly ``env``.

        The descriptor lives for the block: spawn inside it. ``-C`` closes everything above
        the descriptor in sudo, and ``pass_fds`` means the worker's other descriptors never
        reach sudo in the first place.
        """
        payload = json.dumps(self.environment(env)).encode("utf-8")
        fd = anonymous_fd("issuebot-agent-env")
        try:
            _write_all(fd, payload)
            os.lseek(fd, 0, os.SEEK_SET)
            yield Spawn(
                argv=[
                    *self._sudo(),
                    "-C",
                    str(fd + 1),
                    "--",
                    *self._helper("exec", "--env-fd", str(fd), "--", *argv),
                ],
                env=dict(env),
                pass_fds=(fd,),
            )
        finally:
            os.close(fd)

    def run(
        self, argv: Sequence[str], env: Mapping[str, str], *, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        """Run ``argv`` as the account synchronously and capture its output."""
        with self.prepared(argv, env) as spawn:
            return subprocess.run(
                spawn.argv,
                env=spawn.env,
                pass_fds=spawn.pass_fds,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )

    def probe(self, env: Mapping[str, str]) -> str | None:
        """None when the delegation runs ``id -u`` as the account *and* that uid is not this
        process's; else why not.

        The referent is the invoking uid (#111). Comparing the delegated answer with the
        target's uid alone proves that the delegation works, which is not the same as
        proving that it separates: a delegation that ran the command at this process's own
        uid has set up no boundary, whatever account it was asked for, and an account whose
        uid *is* this process's would answer correctly with nothing separated. So the
        target must differ from the invoker before sudo is asked anything, and an answer
        that is the invoker's is reported as no separation, apart from a refusal.
        """
        me = os.getuid()
        try:
            account = self.account()
        except RunAsError as exc:
            return str(exc)
        if account.pw_uid == me:
            return (
                f"agent.run_as names {self.user!r}, this process's own account (uid {me}); "
                "the session would run with no separation"
            )
        try:
            completed = self.run(["id", "-u"], env, timeout=SUDO_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            return f"{self.sudo} did not answer within {SUDO_TIMEOUT_S}s"
        except OSError as exc:
            return f"cannot run {self.sudo!r}: {exc}"
        answer = completed.stdout.strip()
        if completed.returncode == 0 and answer == str(account.pw_uid):
            return None
        if completed.returncode == 0 and answer == str(me):
            return (
                f"{self.sudo} ran the command as this process (uid {me}), not as "
                f"{self.user!r} (uid {account.pw_uid}): no separation"
            )
        if completed.returncode == 0 and answer.isdigit():
            # Separated, but not as asked: a rule that maps the account elsewhere.
            return (
                f"{self.sudo} ran the command as uid {answer}, not as {self.user!r} "
                f"(uid {account.pw_uid})"
            )
        detail = _last_line(completed.stderr) or _last_line(completed.stdout)
        return f"cannot run as {self.user!r}: {detail or f'exit status {completed.returncode}'}"

    def kill_group(self, pgid: int) -> None:
        """SIGKILL the process group as the account. Never raises: the caller's own
        ``killpg`` follows, and a kill that could not be delegated has nothing to add."""
        self._delegate("kill", str(pgid), timeout=SUDO_TIMEOUT_S)

    def remove_tree(self, path: Path) -> None:
        """Remove what the account owns under ``path``; the worker removes its own after."""
        self._delegate("remove", str(path), timeout=REMOVE_TIMEOUT_S)

    def sweep_home(self, home: Path | None = None) -> bool:
        """Clear what a prior session could steer the next one with from the account's home:
        the loadable config under ``~/.claude`` (#101), the shell start-up files a login
        shell reads (#137), the tool config files that can name a command (#151), and the
        steering keys inside the one file that has to survive rather than go, ``gh``'s
        ``hosts.yml`` (#190).

        Delegated, since the home is the account's and closed to the worker's uid; never raises,
        like ``kill_group`` and ``remove_tree``, but unlike them reports whether the helper ran
        and exited 0, because a sweep that silently never happens is a security control with
        no failure signal. ``home`` defaults to the account's own; a caller (the tests) passes
        an explicit path so the sweep can be proved without touching a real home.

        Never the invoking process's own account, whichever way the path was arrived at: this
        unlinks a home's dotfiles, and the home it exists to clear is one at *another* uid.
        ``probe_run_as`` refuses such an account at worker startup and in ``validate`` (#111's
        separation rule), but ``run-once`` runs no probe, so an operator who pointed
        ``agent.run_as`` at their own account would otherwise have their own ``~/.claude`` and
        ``.profile`` swept before the first hook. Refused here, where the removal is, and
        reported like any other sweep that did not run.
        """
        try:
            account = self.account()
        except RunAsError:
            return False
        if account.pw_uid == os.getuid():
            return False
        if home is None:
            home = Path(account.pw_dir)
        # SUDO_TIMEOUT_S, not REMOVE_TIMEOUT_S: this removes a handful of small config entries,
        # not an arbitrary workspace tree. The timeout bounds the worker's wait, not the helper:
        # `subprocess.run` kills `sudo`, while the helper, the account's own process, runs on to
        # completion. A tree deep enough to outlast it reads as a failed sweep here, and the
        # next turn sweeps again.
        return self._delegate("sweep", str(home), timeout=SUDO_TIMEOUT_S)

    def _delegate(self, *args: str, timeout: float) -> bool:
        """Run one helper verb as the account; ``True`` only when it ran and exited 0."""
        argv = [*self._sudo(), "--", *self._helper(*args)]
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            completed = subprocess.run(argv, capture_output=True, timeout=timeout, check=False)
            return completed.returncode == 0
        return False

    def _sudo(self) -> list[str]:
        return [self.sudo, "-n", "-u", self.user]

    @staticmethod
    def _helper(*args: str) -> list[str]:
        # ``-P`` keeps the process's cwd off ``sys.path``: the exec verb runs with the agent's
        # workspace as cwd, and without it a planted ``issuebot/agent/runas.py`` there would
        # shadow the real module (#75). No escalation -- the helper is already the agent -- but
        # the interpreter should resolve to the root-owned package under /app regardless.
        return [sys.executable, "-P", "-m", MODULE, *args]


def _write_all(fd: int, payload: bytes) -> None:
    """Write every byte. A memfd took the lot in one call; a file on a filesystem that fills
    mid-write need not, and a truncated environment reaches the helper as unparseable JSON."""
    view = memoryview(payload)
    while view:
        written = os.write(fd, view)
        if not written:
            raise OSError(errno.EIO, "wrote no bytes of the session environment")
        view = view[written:]


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


# --- the helper: what runs on the far side of the uid change ----------------------------


def _exec(env_fd: int, argv: list[str]) -> NoReturn:
    with os.fdopen(env_fd, "rb") as handle:
        env = json.loads(handle.read())
    if not isinstance(env, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in env.items()
    ):
        raise SystemExit("runas exec: the environment is not a mapping of strings")
    os.execvpe(argv[0], argv, env)


def _kill(pgid: int) -> None:
    # EPERM covers the group leader, sudo, which is the worker's; every process that is the
    # account's has been signalled once any has, which is what the call is for.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)


def _relax(path: Path) -> None:
    """Restore this uid's own access to the directory ``path``, if it is one and it owns it.

    A mode is the owner's to set and the owner's to put back, so a directory this account owns
    can never be a directory it cannot open. Anything else -- another account's, a symlink, a
    file -- is left exactly as it is, and a failure is skipped like every other step of a
    best-effort removal.
    """
    with contextlib.suppress(OSError):
        # `lstat`, so `S_ISDIR` is false for a symlink to a directory and the chmod below can
        # never travel down one.
        st = os.lstat(path)
        if st.st_uid == os.getuid() and stat.S_ISDIR(st.st_mode):
            os.chmod(path, st.st_mode | stat.S_IRWXU)


def _relax_file(path: Path) -> None:
    """``_relax`` for a regular file this account owns, which the sweep needs in one place.

    The directory form above is enough for every *removal*: unlinking a file needs write and
    search on the directory holding it and nothing at all of the file's own mode, which is why
    it declines anything that is not a directory. The one edit the sweep makes (#190,
    ``_sweep_gh_hosts``) has to *read* its target, so a session that plants ``api_host`` in
    ``~/.config/gh/hosts.yml`` and then ``chmod 0000``s it would otherwise keep the plant at no
    cost to itself -- ``gh`` reads the file as its owner, which the plant's author and this
    sweep both are. Owner read and write only, added to whatever is there; the group and other
    bits are left alone, since ``gh`` refuses a ``hosts.yml`` wider than its own ``0600``.
    """
    with contextlib.suppress(OSError):
        st = os.lstat(path)
        if st.st_uid == os.getuid() and stat.S_ISREG(st.st_mode):
            os.chmod(path, st.st_mode | stat.S_IRUSR | stat.S_IWUSR)


def _relax_tree(path: Path) -> None:
    """``_relax`` for ``path`` and every directory under it, top down.

    Top down because ``os.walk`` has to read a directory to reach what is inside it: each level
    is opened before the level below is listed. ``os.walk`` does not follow a link below its
    top, and ``_relax`` reads an ``lstat``, so no chmod travels down one; the *top* is the
    caller's to check, since ``os.walk`` does follow that one (``_sweep`` does).

    ``path`` itself is relaxed, where ``_remove``'s inline loop used to start one level down.
    That reaches one directory more than before on the workspace path, and only ever a
    directory the calling account owns -- a workspace root is the worker's (``SEALED_DIR_MODE``,
    ``WorkspaceManager``), so the uid check declines it there and the removal is unchanged.
    """
    _relax(path)
    for dirpath, dirnames, _filenames in os.walk(path):
        for name in dirnames:
            _relax(Path(dirpath) / name)


def _remove(path: Path) -> None:
    """Remove every entry the caller owns under ``path``, opening its own directories first.

    Anything else -- the worker's ``.issuebot`` state, a directory it cannot empty -- is left
    for the worker, and no failure is reported: the worker's own removal is what decides.
    """
    _relax_tree(path)
    shutil.rmtree(path, onexc=lambda *_: None)


def _walk(root: Path, parts: Sequence[str]) -> Path | None:
    """The path ``parts`` names under ``root``, or the first symlink on the way to it.

    The sweep removes what it is pointed at, so a nested target has to be resolved one
    component at a time: with ``.ssh`` replaced by a symlink, ``root / ".ssh" / "config"``
    names a file inside whatever it points at, and unlinking that would reach outside the home
    -- while the symlink itself is what a session planted and what ``ssh`` would read through.
    So an intermediate symlink is returned instead, to be unlinked like a symlinked surface,
    and ``None`` comes back when a component below one is missing, which is the ordinary case
    of a home that never held the file. Never resolves the final component: whether *that* is a
    symlink is ``_sweep``'s to decide, and it unlinks either way.
    """
    current = root
    for part in parts[:-1]:
        current = current / part
        if current.is_symlink():
            return current
        if not current.is_dir():
            # `is_dir` answers False for a directory this process cannot stat as well as for
            # one that is not there, and the difference matters: a session that plants
            # `~/.config/git/config` and closes `~/.config` to search would otherwise have the
            # sweep yield no target at all, where `_sweep`'s retry cannot reach it. The modes
            # are this account's own (`_relax`), so put them back and ask again; a component
            # that is really absent, or really not a directory, still ends the walk.
            if not _exists(current):
                return None
            _relax(current.parent)
            _relax(current)
            if current.is_symlink():
                return current
            if not current.is_dir():
                return None
    return current / parts[-1]


def _sweep_targets(home: Path) -> Iterator[Path]:
    """Every path the sweep removes under ``home``: the shell start-up files, the tool config
    files, ``gh``'s extension directory, the named ``.claude`` surfaces and each project's auto
    memory directory.

    ``projects`` and each entry in it are walked, never followed: claude
    creates real directories there, so a symlink at either level is a session's, planted to
    point claude's memory read at a tree the sweep would not visit, and it is yielded as the
    target -- unlinked like a symlinked surface -- rather than stepped through. ``_walk``
    applies the same rule to the nested entries of ``TOOL_CONFIG_SWEEP`` and
    ``TOOL_EXTENSION_SWEEP``, every component of which is one a session could replace."""
    yield from (home / name for name in SHELL_STARTUP_SWEEP)
    for parts in (*TOOL_CONFIG_SWEEP, *TOOL_EXTENSION_SWEEP):
        target = _walk(home, parts)
        if target is not None:
            yield target
    # Through ``_walk`` as well, rather than by joining: the image creates ``.claude`` as a real
    # directory owned by the account, so a link there is a session's, and following it would have
    # this sweep delete the named entries inside whatever tree it points at -- the rule
    # ``projects/<project>`` has always had, applied one level up. Going through ``_walk`` is
    # also what keeps that check from resting on the home being readable by luck: it relaxes a
    # component it cannot stat rather than answering ``False`` for it.
    for name in CLAUDE_HOME_SWEEP:
        target = _walk(home, (CLAUDE_HOME_DIR, name))
        if target is not None:
            yield target
    projects_name, memory_name = CLAUDE_HOME_MEMORY_DIR
    projects = _walk(home, (CLAUDE_HOME_DIR, projects_name))
    if projects is None:
        return
    # A link at either level -- ``.claude`` itself, which ``_walk`` returns in place of what is
    # under it, or ``projects`` -- is the target, and nothing below it is visited.
    if projects.is_symlink():
        yield projects
        return
    if not projects.is_dir():
        return
    # Relaxed before it is read rather than after the read failed, which is the one place the
    # sweep does that: reaching auto memory needs both *read* on ``projects``, to list the
    # project directories, and *search*, to tell a directory from a link -- and a session can
    # drop either one on its own, leaving a listing whose names cannot be classified and so a
    # target that is never yielded for ``_sweep``'s retry to repair. One chmod on a directory
    # this account owns, against a mode game with no other cost to the plant: ``claude`` opens
    # a path it already knows and lists nothing.
    _relax(projects)
    for project in _entries(projects):
        if project.is_symlink():
            yield project
        elif project.is_dir():
            yield project / memory_name


def _entries(path: Path) -> list[Path]:
    """What ``path`` holds, with the modes put back if it will not list.

    Listing a directory needs *read* on it, where opening a file inside one by name needs only
    search -- so a session that plants ``projects/<project>/memory/`` and drops read on
    ``projects`` would keep it: the listing this walk depends on fails, no target is yielded and
    ``_sweep``'s retry never sees one, while ``claude`` opens the planted path by name as
    before. The mode is the account's own, like every other in this home, so the repair is the
    same one (``_relax``) and the listing is asked again. Empty when it still will not answer,
    which is the best-effort rule the rest of the sweep keeps.
    """
    with contextlib.suppress(OSError):
        return list(path.iterdir())
    _relax(path)
    with contextlib.suppress(OSError):
        return list(path.iterdir())
    return []


class _HostsLoader(yaml.SafeLoader):
    """``SafeLoader`` with the implicit scalar resolvers removed, so every plain scalar loads as
    the text ``gh`` wrote (#190).

    The sweep parses ``hosts.yml`` only to drop keys from it, and then writes the rest back, so
    the round trip has to be value-faithful for a credential file. PyYAML resolves YAML 1.1
    scalars, where ``go-yaml`` -- which is what reads this file -- does not: a ``user: no`` would
    come back ``user: false``, and the same for ``on``, ``off``, ``y``, ``n`` and the sexagesimal
    forms. Loading every plain scalar as a string and letting the dumper quote what needs quoting
    keeps what was there, and costs nothing, since nothing here is compared as a number or a
    boolean -- only key names are looked at.
    """


_HostsLoader.yaml_implicit_resolvers = {}


def _sweep_gh_hosts(home: Path) -> bool:
    """Remove the steering keys (``GH_HOSTS_STEERING_KEYS``) from ``~/.config/gh/hosts.yml``,
    keeping everything else in it (#190).

    The one place the sweep looks *inside* a file rather than removing it, because this file is
    credential state the next session may authenticate with and a sweep that took it would cost
    every deployment more than the channel in it does. The keys it removes are the closed set
    ``gh config set -h <host>`` can write, none of which is credential state, so ``oauth_token``,
    ``user`` and the ``users:`` subtree come through untouched.

    Only the keys directly under a host, never deeper: a steering key inside the ``users:``
    subtree is measured *not* honoured -- ``users.<name>.api_host`` left the request on the real
    ``api.github.com`` where the same key one level up re-pointed it -- so the subtree that holds
    the per-account tokens can be preserved whole without leaving the channel open under it.

    Best-effort and fail-safe, in that order: anything this cannot read, parse or understand as
    the small mapping-of-hosts ``gh`` writes keeps its contents exactly as they are, since
    rewriting a credential file on a guess is the one outcome worse than the plant. (Its *mode*
    may have been widened to the owner read and write ``gh`` needs anyway, which is
    ``_relax_file``'s repair and the only mark a declined file carries.) The contents are not
    written at all -- not even rewritten identically -- unless a key actually came out, so a
    home no session has planted in keeps its ``hosts.yml`` byte for byte, inode included.

    A symlink at that name, or on the way to it, is unlinked instead -- the rule every other
    surface in this sweep has, and ``_walk``'s, which yields the first link it meets rather than
    descending through it. ``gh`` writes a regular file in a real directory, so a link at either
    is a session's redirection, and editing through one would rewrite a file outside the home.

    Returns whether the file was resolved -- edited, or found to need no edit -- and ``False``
    for every way of declining above. That answer is the *only* one this sweep gives, and it is
    why it is given at all: the removals elsewhere are best-effort because a target still present
    is a target the next sweep tries again, where declining here is *deterministic*. A document
    this cannot parse is one it will never parse, so a plant beside it would survive for the
    container's lifetime -- and without a signal nobody would know. The helper's exit status
    carries it, which ``WorkspaceManager`` logs as ``claude_home_sweep_failed``: a warning every
    turn, which is loud, and correct, because a credential file the sweep cannot edit is a
    deployment fault a person has to look at.
    """
    target = _walk(home, GH_HOSTS_FILE)
    if target is None:
        return True
    if target.is_symlink():
        _remove_swept(target)
        return not _exists(target)
    document = _read_gh_hosts(target)
    if document is None:
        # Absence is not a decline, it is the ordinary case: a home that never held the file, or
        # one whose `.config/gh` holds only `config.yml`. `_exists` is the same distinction the
        # removals make -- only `FileNotFoundError` is an absence, and a directory closed to
        # search answers `EACCES` for everything inside it, which is a decline and must report.
        return not _exists(target)
    parsed, seen = document
    stripped = {host: _stripped_host(entry) for host, entry in parsed.items()}
    if stripped == parsed:
        return True
    return _replace_gh_hosts(target, stripped, seen)


def _stripped_host(entry: object) -> object:
    """One host's entry with ``gh``'s configuration keys removed, at both levels it writes them.

    Host level is where ``gh`` reads them. The ``users.<name>`` subtree is where it *mirrors*
    them: ``gh config set -h <host> <key>`` writes the key twice once the file names a user, and
    creates the subtree if it has to. Those copies are measured inert on this ``gh`` -- after a
    host-level sweep the value no longer resolves -- but so are thirteen of the sixteen at host
    level, and they are removed for the same reason: a key that does nothing costs nothing to
    remove, where leaving a complete second copy of every planted key in the file costs the
    channel back the day a release starts reading it. ``oauth_token`` is what the subtree is for
    and is not one of them, so the per-account credentials come through.

    A value nested past ``GH_HOSTS_MAX_DEPTH`` takes its key with it, whichever level it is on.
    """
    if not isinstance(entry, dict):
        return entry
    kept: dict = {}
    for key, value in entry.items():
        if key in GH_HOSTS_STEERING_KEYS or _too_deep(value):
            continue
        kept[key] = (
            {name: _stripped_host(user) for name, user in value.items()}
            if key == "users" and isinstance(value, dict)
            else value
        )
    return kept


def _too_deep(value: object) -> bool:
    """Whether ``value`` nests past ``GH_HOSTS_MAX_DEPTH``, measured without recursing.

    Iterative on purpose: the whole point is a document deep enough to exhaust the interpreter's
    stack, so the check for it cannot be the thing that does. Breadth-first with an explicit
    stack, and it stops at the first level past the bound rather than walking the whole tree.
    """
    level: list[object] = [value]
    for _ in range(GH_HOSTS_MAX_DEPTH):
        below: list[object] = []
        for item in level:
            if isinstance(item, dict):
                below.extend(item.values())
            elif isinstance(item, list | tuple):
                below.extend(item)
        if not below:
            return False
        level = below
    return True


def _read_gh_hosts(target: Path) -> tuple[dict, os.stat_result] | None:
    """The mapping ``hosts.yml`` parses to and the file it was read from, or ``None``.

    ``None`` covers every way this can decline: a file that will not open even with the modes
    put back, one over ``GH_HOSTS_LIMIT``, bytes that are not UTF-8 or not YAML, and a document
    that is not the mapping of host names ``gh`` writes. The modes are put back the way the rest
    of the sweep does, since a session that drops read on its own ``hosts.yml`` would otherwise
    keep a plant at no cost to itself -- ``gh`` opens the path it already knows.
    """
    seen = _read_capped(target)
    if seen is None:
        _relax(target.parent)
        _relax_file(target)
        seen = _read_capped(target)
    if seen is None:
        return None
    text, st = seen
    try:
        # `_HostsLoader` is a `SafeLoader`; only its scalar resolvers differ.
        parsed = yaml.load(text, Loader=_HostsLoader)
    except yaml.YAMLError, RecursionError:
        # `RecursionError` beside `YAMLError` because PyYAML's scanner recurses per nesting
        # level, and a document a few thousand deep -- well inside `GH_HOSTS_LIMIT`, a few
        # hundred bytes of brackets -- raises it rather than complaining. It is not a
        # `YAMLError`, so it would otherwise leave `_sweep` altogether, as a traceback.
        # Catching it does *not* strip the plant beside it, and must not be mistaken for a fix
        # for that: the file is declined, and what makes the decline honest is that it is
        # reported (`_sweep_gh_hosts` returns False, the helper exits non-zero). The dump side
        # of the same problem *is* fixed rather than declined, by `GH_HOSTS_MAX_DEPTH`: a key
        # whose value nests past what `gh` writes is dropped, so a document that parses can
        # always be written back.
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed, st


def _read_capped(target: Path) -> tuple[str, os.stat_result] | None:
    """At most ``GH_HOSTS_LIMIT`` bytes of ``target`` as text, with what it was read from.

    ``O_NOFOLLOW`` because the caller's symlink check and this open are two steps, and the
    session owns the directory between them. ``O_NONBLOCK`` and the ``fstat`` for the reason
    ``Boundary.read`` has both (#104): a session that replaces its own ``hosts.yml`` with a FIFO
    would otherwise have this ``open`` wait for a writer that never comes, and the sweep runs
    before every turn and every hook -- so the plant would cost a hung helper per turn and a
    ``claude_home_sweep_failed`` warning, where declining a file that is not a regular file
    costs the plant nothing it did not already have. One byte past the cap is read deliberately,
    so a file *at* the limit is told from one over it.
    """
    fd = None
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        # To the end rather than one `os.read`: a short read is allowed to happen, and a
        # truncated document that still parses would be written back over the whole file --
        # which the staleness guard could not catch, the file not having changed.
        raw = b""
        while len(raw) <= GH_HOSTS_LIMIT:
            chunk = os.read(fd, GH_HOSTS_LIMIT + 1 - len(raw))
            if not chunk:
                break
            raw += chunk
    except OSError:
        return None
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
    if len(raw) > GH_HOSTS_LIMIT:
        return None
    try:
        return raw.decode(), st
    except UnicodeDecodeError:
        return None


def _replace_gh_hosts(target: Path, stripped: dict, seen: os.stat_result) -> bool:
    """Write ``stripped`` over ``target`` atomically, or leave the file as it was.

    Through a temporary file in the same directory and ``os.replace``, so a session's ``gh``
    running beside this sweep reads either the old document or the new one and never a partial
    write of its own credentials. The mode is the original's rather than the umask's, which is
    about the file and not about ``gh``: ``gh`` writes ``hosts.yml`` ``0600`` but reads a wider
    one without complaint (measured), so nothing would *report* a sweep that quietly widened the
    permissions on a file holding a token.

    ``seen`` is the file the document was parsed from, and the write is declined unless the name
    still resolves to it. Reading and writing are two steps, the session owns the directory
    between them, and ``gh`` rewrites this file on ordinary commands of its own -- it normalises
    the document and it refreshes an OAuth token in place -- so a rename over a file that moved
    in that window would discard a credential ``gh`` had just written. Declining costs the plant
    one more turn, where the sweep runs again; the other order costs a login.

    The file also has to be this account's own, the rule ``_relax`` and ``_relax_file`` keep: a
    ``hosts.yml`` an operator seeded as root is not a session's plant, and replacing it with an
    account-owned copy would hand the next session a file it can rewrite freely.
    """
    # `RecursionError` beside the other two as a backstop rather than as the answer:
    # `GH_HOSTS_MAX_DEPTH` drops the keys that would make the representer recurse, so reaching
    # this should not be possible. A sweep must not raise whether or not that reasoning holds.
    replaced = False
    with contextlib.suppress(OSError, yaml.YAMLError, RecursionError):
        # The temporary file is created in this directory and renamed over the target, so the
        # replace needs write and search on it -- the same bits `_sweep`'s retry puts back for
        # a removal, and the account's own to set either way.
        _relax(target.parent)
        # ``lstat``, so a name that has become a link is declined rather than measured through.
        # ``os.replace`` would unlink such a link rather than follow it, so nothing outside the
        # home could be written either way; what this refuses is rewriting a file whose identity
        # is no longer the one the document came from.
        st = os.lstat(target)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return
        if (st.st_ino, st.st_dev, st.st_mtime_ns, st.st_size) != (
            seen.st_ino,
            seen.st_dev,
            seen.st_mtime_ns,
            seen.st_size,
        ):
            return
        mode = stat.S_IMODE(st.st_mode)
        handle, temporary = tempfile.mkstemp(dir=target.parent, prefix=".hosts-", suffix=".yml")
        try:
            # No handler around `os.fdopen`: measured, CPython's `io.open` closes the
            # descriptor itself when it fails after taking it, so closing it here would be a
            # double close rather than the leak it looks like a guard against.
            with os.fdopen(handle, "w") as stream:
                yaml.safe_dump(stripped, stream, default_flow_style=False, sort_keys=False)
                # Flushed and synced before the rename: the rename is what makes the new file
                # the credential, and a rename that reached the disk ahead of the bytes would
                # leave a truncated `hosts.yml` -- the credential loss this whole function is
                # shaped to avoid -- across an unclean shutdown.
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, mode)
            os.replace(temporary, target)
            replaced = True
        finally:
            # A `finally` rather than an `except` clause, so the temporary file is cleaned up
            # whichever of the steps above raised and without naming their exception types.
            if not replaced:
                with contextlib.suppress(OSError):
                    os.unlink(temporary)
    return replaced
    # Suppressed rather than reported: the replace is atomic, so a failure leaves the original
    # file intact and still carrying the plant, and the next turn sweeps again. This helper's
    # exit status is what ``sweep_home`` reports, and a sweep that cleared every other surface
    # should not read as a total failure because one edit did not land.


def _sweep(home: Path) -> bool:
    """Remove, from the account's ``home``, what a prior session could steer the next one with:
    its shell start-up files (``SHELL_STARTUP_SWEEP``), the tool config files that can name a
    command or re-point a tool's transport (``TOOL_CONFIG_SWEEP``), the directory ``gh``
    dispatches its extensions from (``TOOL_EXTENSION_SWEEP``) and the loadable config surfaces
    under ``.claude``
    (``CLAUDE_HOME_SWEEP`` and each project's ``CLAUDE_HOME_MEMORY_DIR``).

    Keeps the credential and claude's own runtime state -- and everything else in the home,
    ``.claude.json``, a tool's cache or state directory included -- by naming only what it
    removes.
    Best-effort: an entry that is absent or cannot be removed is skipped, and a symlink is
    unlinked rather than followed, so the tree it points at is never touched.

    A target that is still there after the first attempt is tried once more with the modes put
    back first (``_relax``), because this runs as the account whose home it is clearing and
    every directory in it is that account's own. Unlinking a file needs write on the directory
    holding it and reaching one needs search, while ``git``, ``ssh`` and ``claude`` need only to
    read, so a session that plants ``~/.ssh/config`` and then drops either bit on ``~/.ssh`` --
    or on the home itself, which reaches every list at once -- would otherwise keep its plant at
    no cost to itself, and the sweep would report success. The modes are the plant's, not a
    deployment's: the repair is the one ``_remove`` already makes for a workspace tree, and the
    retry is what makes the removal the account's decision rather than the previous session's.
    """
    for target in _sweep_targets(home):
        _remove_swept(target)
        if _exists(target):
            _relax(target.parent)
            if not target.is_symlink():
                # ``os.walk`` refuses to follow a link *below* its top but follows the top
                # itself, and a swept target that is a link is one a session chose: walking it
                # would widen modes across whatever tree it points at -- any size, any place --
                # for no gain, since unlinking a link needs the parent's bits and nothing of
                # its target's. Relaxing the parent above is the whole repair for that case.
                _relax_tree(target)
            _remove_swept(target)
    # After the removals rather than among them, for two reasons that point the same way: an
    # intermediate symlink on the way to it (``~/.config`` replaced by a link) is one of the
    # targets above and is gone by now, so the walk below resolves inside the real home; and
    # this is an edit rather than a removal, so it belongs after every path-level decision has
    # been made.
    return _sweep_gh_hosts(home)


def _remove_swept(target: Path) -> None:
    """One attempt at one swept path: the link or file unlinked, the directory removed whole."""
    with contextlib.suppress(OSError):
        if target.is_symlink() or not target.is_dir():
            target.unlink()
        else:
            shutil.rmtree(target, onexc=lambda *_: None)


def _exists(path: Path) -> bool:
    """Whether anything may be at ``path``: ``False`` only for a definite absence.

    The question this answers is "is there still something here to retry", so the two failures
    have to be told apart. A directory the session closed to *search* (``chmod 0600``, ``0000``)
    answers ``EACCES`` rather than ``ENOENT`` for everything inside it, and reading that as an
    empty home would skip the very retry the mode is what makes necessary. Only
    ``FileNotFoundError`` is an absence; anything else is an answer this process cannot get yet,
    and the retry is what gets it. A broken symlink is present, since ``lstat`` does not follow.
    """
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=f"python -m {MODULE}")
    verbs = parser.add_subparsers(dest="verb", required=True)
    run = verbs.add_parser("exec")
    run.add_argument("--env-fd", type=int, required=True)
    run.add_argument("argv", nargs=argparse.REMAINDER)
    kill = verbs.add_parser("kill")
    kill.add_argument("pgid", type=int)
    remove = verbs.add_parser("remove")
    remove.add_argument("path", type=Path)
    sweep = verbs.add_parser("sweep")
    sweep.add_argument("path", type=Path)
    args = parser.parse_args(argv)
    if args.verb == "exec":
        command = list(args.argv)
        if command and command[0] == "--":
            command = command[1:]
        if not command:
            parser.error("exec: no command")
        _exec(args.env_fd, command)
    elif args.verb == "kill":
        _kill(args.pgid)
    elif args.verb == "sweep":
        # The one verb with an answer of its own: every removal here is best effort, because a
        # target still present is one the next sweep tries again, but the ``hosts.yml`` edit
        # declines *deterministically* -- a document it cannot parse is one it will never parse.
        # So a decline exits non-zero and ``WorkspaceManager`` logs ``claude_home_sweep_failed``,
        # rather than a plant surviving the container's lifetime with nothing said about it.
        if not _sweep(args.path):
            return 1
    else:
        _remove(args.path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
