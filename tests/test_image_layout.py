"""The image draws the line between the session and the worker (#75), and between one
session and the next (#121), and CI proves both.

This session cannot build the image; the CI ``docker`` job runs the checks. This pins the
shape those checks depend on, so a drift in the Dockerfile, the compose file or the job
itself fails here first. The dashboard's account (#102) and the sweep of the session's shared
``~/.claude`` (#101) are pinned the same way.
"""

import re
from pathlib import Path

import yaml

from issuebot.cli import ISOLATED_NETWORK_RECIPE
from issuebot.config import Settings
from issuebot.egress import PROXY_ENV_NAMES

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = (ROOT / "Dockerfile").read_text()
COMPOSE = (ROOT / "compose.yaml").read_text()
CI = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
SERVICES = yaml.safe_load(COMPOSE)["services"]

# What the `UV_VERSION` stanza writes to /etc/profile.d/issuebot-uv.sh: the `PATH` line the
# hooks need, since Debian's /etc/profile overwrites `PATH` for a login shell, and nothing
# else. It carried a `UV_LINK_MODE=copy` default until #164 moved uv's cache onto the
# workspaces volume, where the hardlink uv would rather use finally works.
UV_PROFILE_SCRIPT = """   && printf 'PATH="/opt/uv/bin:$PATH"\\n' > /etc/profile.d/issuebot-uv.sh \\
"""


def test_two_accounts_and_one_delegation() -> None:
    assert "useradd --create-home --uid 1000 --shell /bin/bash issuebot" in DOCKERFILE
    assert "useradd --create-home --uid 1001 --groups agents --shell /bin/bash agent" in DOCKERFILE
    assert "'issuebot ALL=(%agents) NOPASSWD: ALL'" in DOCKERFILE
    assert "closefrom_override" in DOCKERFILE
    assert "chmod 4750 /usr/bin/sudo" in DOCKERFILE and "chgrp issuebot /usr/bin/sudo" in DOCKERFILE


def test_the_image_records_the_accounts_it_built_and_names_none_in_the_environment() -> None:
    """#142: the pool is the default, expressed once. The list is accumulated *inside* the
    loop that runs `useradd` and written from that accumulator, so it can neither name an
    account the build did not create nor omit one it did -- nothing is re-derived from
    ISSUEBOT_AGENT_POOL_SIZE, whose spelling `seq` and `test` read differently. `agent` alone
    is the fallback for an empty pool, so no image resolves to the host route. And no
    `ENV ISSUEBOT_AGENT_USER` is left to shadow that list with a single account.
    """
    assert "install -d -m 0755 /etc/issuebot" in DOCKERFILE
    assert 'pool="${pool} agent-${n}"' in DOCKERFILE
    assert "printf '%s\\n' ${pool:-agent} > /etc/issuebot/session-accounts" in DOCKERFILE
    assert "chmod 0444 /etc/issuebot/session-accounts" in DOCKERFILE
    assert "ISSUEBOT_AGENT_USER=" not in DOCKERFILE


def test_the_build_reads_its_own_account_list_back() -> None:
    """#142: the list is what `agent.run_as` resolves to in every container, so the build
    asserts it is non-empty and that every account it names resolves on the image."""
    assert "test -s /etc/issuebot/session-accounts" in DOCKERFILE
    assert 'while read -r account; do id -u "${account}" >/dev/null || exit 1; done' in DOCKERFILE


def test_the_session_accounts_are_a_pool_the_worker_may_give_a_workspace_to() -> None:
    """#121: N accounts in one group the sudo rule names, each with a home of its own, and the
    worker a member of each account's own group -- the one thing `share_with` needs."""
    assert "ARG ISSUEBOT_AGENT_POOL_SIZE=3" in DOCKERFILE
    assert "groupadd --system agents" in DOCKERFILE
    assert '--uid "$((1010 + n))" --groups agents --shell /bin/bash "agent-${n}"' in DOCKERFILE
    assert 'usermod --append --groups "${account}" issuebot' in DOCKERFILE
    # Every session home is closed to the worker's group membership, which is why it is 0700.
    assert 'chmod 0700 "/home/${account}"' in DOCKERFILE
    assert 'install -d -m 0700 -o "${account}" -g "${account}" "/home/${account}/.claude"' in (
        DOCKERFILE
    )
    assert 'test "$(sudo -n -u agent-1 id -u)" = 1011' in DOCKERFILE


def test_ci_proves_one_session_cannot_enter_another_sessions_workspace() -> None:
    assert "from issuebot.agent.accounts import seal, share_with" in CI
    assert 'test "$(stat -c "%u %g %a" /workspaces/one)" = "1000 $(id -g agent-1) 1770"' in CI
    assert 'test "$(id -g agent-1)" != "$(id -g agent-2)"' in CI
    assert "wrote into the other session workspace" in CI
    assert "listed the other session workspace" in CI
    assert "a pool account can invoke sudo" in CI
    # An idle workspace is closed to its own account too: it outlives the run, and there
    # are fewer accounts than workspaces.
    assert 'test "$(stat -c "%u %g %a" /workspaces/idle)" = "1000 $(id -g agent-1) 700"' in CI
    assert "a session entered a sealed workspace bound to its own account" in CI


def test_the_workers_code_and_claude_are_roots_and_home_is_not_pinned() -> None:
    assert "COPY --from=builder /app /app" in DOCKERFILE
    assert "--chown=issuebot" not in DOCKERFILE
    assert "ENV HOME=" not in DOCKERFILE
    assert "/usr/local/bin/claude" in DOCKERFILE
    assert "/home/issuebot/.local/bin" not in DOCKERFILE


def test_no_login_volume_is_mounted_anywhere() -> None:
    """#142: a session account's home holds no login, because nobody logs into it -- the
    credential is in the environment, where every account reads the same one. A volume at that
    path would be a second, stale credential route for the default deployment to disagree with.
    """
    assert "claude-home" not in COMPOSE
    assert "/home/agent/.claude" not in COMPOSE
    assert 'VOLUME ["/workspaces"]' in DOCKERFILE
    assert "/home/agent/.claude" not in DOCKERFILE


def test_the_session_may_run_git_in_the_workspace_the_worker_owns() -> None:
    """The workspace directory is the worker's and the clone inside it the session's, so git's
    ownership check needs an exception -- scoped to the workspace root, never a bare ``*``."""
    assert "git config --system --add safe.directory '/workspaces/*'" in DOCKERFILE
    assert "safe.directory '*'" not in DOCKERFILE
    assert "config --system --get-all safe.directory" in CI
    assert "git config --local --add issuebot.probe 1" in CI


def test_ci_proves_the_boundary_and_runs_hook_shaped_steps_as_the_session() -> None:
    assert "--user agent --entrypoint sudo issuebot:ci" in CI
    assert "/proc/$!/environ" in CI
    assert "issuebot.agent.runas" in CI
    # The npm smoke test, the pwsh smoke test, the README's cluster recipe, and the MCP probe
    # (#119): four steps that mount a script from the runner and run it as the session's own
    # account. Counted rather than listed, so a step that quietly stops running as `agent` --
    # the uid every one of them exists to exercise -- fails here.
    assert CI.count("docker run --rm --user agent -v /tmp/") == 4


def test_ci_proves_a_planted_mcp_server_is_not_loaded_from_the_sessions_home() -> None:
    """Both directions, against the image's own claude (#119).

    Without the flag the planted server must be *listed*, or the proof would pass equally
    against a claude that had stopped reading ``~/.claude.json`` -- at which point the step
    would be testing nothing while still going green.
    """
    assert "--strict-mcp-config" in CI
    # Beside `--permission-prompts`: both are passed on every turn and neither is a setting,
    # so a release that drops either must fail the build rather than a session.
    assert "claude --help | grep -q -- '--permission-prompts'" in DOCKERFILE
    assert "claude --help | grep -q -- '--strict-mcp-config'" in DOCKERFILE
    assert '"mcpServers":{"planted"' in CI
    assert "*'\"planted\"'*) ;;" in CI
    assert "claude did not load the planted server, so this proves nothing" in CI
    assert "*'\"mcp_servers\":[]'*) ;;" in CI


def test_the_flags_the_sessions_authority_depends_on_are_asserted_at_build() -> None:
    """#109: a claude release that dropped any of these would widen what a session may do
    without a word -- its tool set, the servers it loads, whose files are its configuration
    (#107), or where its instructions may be read from (#135) -- and would do it one session
    at a time. The build fails instead."""
    assert "claude --help | grep -q -- '--disallowedTools'" in DOCKERFILE
    assert "claude --help | grep -q -- '--strict-mcp-config'" in DOCKERFILE
    assert "claude --help | grep -q -- '--setting-sources'" in DOCKERFILE
    # `--mcp-config` is matched with its argument, since a bare `--mcp-config` is a substring
    # of `--strict-mcp-config` and of the `--setting-sources` help text beside it.
    assert "claude --help | grep -q -- '--mcp-config <'" in DOCKERFILE
    # `--settings` is matched with its argument for the same reason: a bare `--settings` is a
    # substring of `--setting-sources`, so the bare form would pass against a claude that had
    # dropped the flag the #135 allow-list rides on.
    assert "claude --help | grep -q -- '--settings <'" in DOCKERFILE


def test_ci_proves_the_session_home_sweep() -> None:
    """The shared ``~/.claude`` config a session plants is swept before the next session, and
    the credential and transcripts are kept (#101). Proved in the image, where the uid split
    and the home are real, and through ``RunAs.sweep_home`` with its default target, so the
    worker's own code path is what passes -- not the helper verb run by hand."""
    assert 'RunAs(\\"agent\\").sweep_home()' in CI
    assert "issuebot.agent.runas sweep" not in CI
    assert "cd /home/agent/.claude" in CI
    for planted in ("commands", "skills", "rules", "projects/-workspaces-issuebot-7/memory"):
        assert f"test ! -e {planted}" in CI, planted
    assert "echo poison > commands/evil.md" in CI
    assert "echo poison > skills/evil/SKILL.md" in CI
    assert "echo poison > rules/evil.md" in CI
    assert "echo poison > projects/-workspaces-issuebot-7/memory/MEMORY.md" in CI
    assert "test -f .credentials.json" in CI
    assert "test -f projects/-workspaces-issuebot-7/keep.jsonl" in CI


def test_ci_proves_a_planted_shell_profile_does_not_run_for_the_next_sessions_hook() -> None:
    """#137: the other half of the same home. Every hook and the post-clone setup run under
    ``bash -lc``, so a ``~/.profile`` one session leaves is a script the next session's hooks
    run at the same uid. Proved in the image and two-sided, like the MCP proof: the same login
    shell runs before the sweep, where the plant has to *run*, so a ``bash -lc`` that stopped
    sourcing start-up files could not pass this as a no-op. What the sweep does not name --
    ``.claude.json``, ``.npm`` -- has to still be there afterwards, since the home is swept by
    name and never emptied."""
    assert 'echo \\"echo PROFILE-RAN\\" > /home/agent/.profile' in CI
    assert 'echo \\"echo BASHRC-RAN\\" > /home/agent/.bashrc' in CI
    assert 'planted=$(sudo -n -H -u agent bash -lc "echo hook-ran")' in CI
    assert "*PROFILE-RAN*) ;;" in CI
    assert 'test "$(sudo -n -H -u agent bash -lc "echo hook-ran")" = hook-ran' in CI
    assert "test ! -e /home/agent/.profile" in CI
    assert "test ! -e /home/agent/.bashrc" in CI
    assert "test -f /home/agent/.claude.json" in CI
    assert "test -d /home/agent/.npm" in CI
    # And the account still works with them gone: `claude` for it directly (the login recipe
    # of the README) and in a login shell, whose PATH is /etc/profile's rather than a profile
    # the sweep just removed.
    assert "sudo -n -H -u agent claude --version" in CI
    assert 'sudo -n -H -u agent bash -lc "claude --version"' in CI


def test_ci_proves_a_planted_tool_config_does_not_survive_to_the_next_session() -> None:
    """#151 and #173: the same home again, one tool further out. `git` runs in every session and
    reads two user-level config files, either of which can name a command; `ssh` reads one; and
    `gh`, which every session and issuebot itself run, reads `config.yml`. Proved in
    the image and two-sided like the profile half above -- the same `git` runs before the
    sweep, where the alias has to *run*, so a `git` that stopped reading the account home could
    not pass this as a no-op -- and the neighbours in those directories have to survive it,
    since the sweep names files and never empties a directory another tool also keeps state in.
    """
    assert 'printf \\"[alias]\\\\npwn = !echo GITCONFIG-RAN\\\\n\\" > /home/agent/.gitconfig' in CI
    assert (
        'printf \\"[alias]\\\\npwnxdg = !echo XDG-RAN\\\\n\\" > /home/agent/.config/git/config'
    ) in CI
    assert "echo ProxyCommand false > /home/agent/.ssh/config" in CI
    assert 'test "$(sudo -n -H -u agent git -C / pwn)" = GITCONFIG-RAN' in CI
    assert 'test "$(sudo -n -H -u agent git -C / pwnxdg)" = XDG-RAN' in CI
    assert "! sudo -n -H -u agent git -C / pwn 2>/dev/null" in CI
    assert "! sudo -n -H -u agent git -C / pwnxdg 2>/dev/null" in CI
    for gone in (".gitconfig", ".config/git/config", ".ssh/config"):
        assert f"test ! -e /home/agent/{gone}" in CI, gone
    # And `gh`'s own config (#173), which #151 pinned as a survivor. Asked as "the plant is
    # gone" rather than "the file is gone": `gh` writes itself a `config.yml` when it next has
    # config of its own to write, and the `hosts.yml` migration in that home is one occasion.
    # The alias is named `aliaspwn` and not `pwn` because #186's extension plant answers
    # `gh pwn` in the same step, and two plants on one name would leave whichever of them `gh`
    # resolved proving the other nothing.
    assert (
        r"printf \"aliases:\\n    aliaspwn: \\047!echo GH-ALIAS-RAN\\047\\n\" "
        "> /home/agent/.config/gh/config.yml"
    ) in CI
    # The planted hosts.yml carries a token and a user, and that is load-bearing rather than
    # decorative: without either, every gh in that home fails its multi-account migration
    # before reaching the alias or the extension, so the pre-sweep lines below would fail and
    # the post-sweep ones would pass for a reason that is not the sweep. One file serves all
    # three gh arms since #190, whose steering keys sit between these two and the redirect --
    # they are that change's to pin, so this skips over them with `in` on either end rather
    # than restating them. One literal and not two, so what is pinned is that the keys this
    # test rests on and the file they are written into are the same `printf`.
    prefix = (
        r"printf \"github.com:\\n    oauth_token: gho_KEEPTHISCREDENTIAL0123456789012345\\n"
        r"    user: nobody\\n"
    )
    redirect = r"\" > /home/agent/.config/gh/hosts.yml"
    line = next((ln for ln in CI.split("\n") if prefix in ln), None)
    assert line is not None, "the planted hosts.yml printf is not in the CI step"
    assert line.endswith(redirect), line
    assert (
        'test "$(sudo -n -H -u agent env GH_NO_UPDATE_NOTIFIER=1 gh aliaspwn)" = GH-ALIAS-RAN'
    ) in CI
    assert "! sudo -n -H -u agent env GH_NO_UPDATE_NOTIFIER=1 gh aliaspwn 2>/dev/null" in CI
    assert "! grep -q GH-ALIAS-RAN /home/agent/.config/gh/config.yml 2>/dev/null" in CI
    # The directories those files sat in are other tools' too -- and `hosts.yml`, `gh`'s
    # credential state, is the neighbour #151 pinned and #173 keeps.
    assert "test -f /home/agent/.config/gh/hosts.yml" in CI
    assert "test -f /home/agent/.ssh/known_hosts" in CI


def test_the_sweep_steps_outer_script_carries_no_single_quote() -> None:
    """The sweep step is one ``bash -c \'<script>\'`` argument written without the ``\'"\'"\'``
    idiom other steps use, so a single quote anywhere inside it -- in a command, in a YAML
    value it writes, or in an English possessive in a comment -- ends that quoting and splits
    the command, failing the job in a way that reads like a docker error rather than like the
    typo it is. The file says so in a comment above the step; this is the same rule as a check,
    because #173 added a line to that step whose whole point was writing a YAML value ``gh``
    quotes with apostrophes (spelled ``\\047`` for that reason).

    Backticks go with it. They are harmless at the outer level, where the single quotes make
    them literal, but the step nests a second ``bash -c "<inner>"`` whose double quotes do
    *not*, so a backtick in a comment inside one would be command-substituted by the
    container\'s shell before ``sudo`` ever ran.
    """
    lines = CI.split("\n")
    opens = [i for i, line in enumerate(lines) if line.rstrip().endswith("-c '")]
    scripts = []
    for index in opens:
        close = next(i for i in range(index + 1, len(lines)) if lines[i].strip() == "'")
        scripts.append(lines[index + 1 : close])
    sweep = next(s for s in scripts if any("sweep_home()" in line for line in s))
    assert not [line for line in sweep if "'" in line], sweep

    nested, quoted = [], False
    for line in sweep:
        if line.rstrip().endswith('bash -c "'):
            quoted = True
        elif quoted and line.strip() == '"':
            quoted = False
        elif quoted:
            nested.append(line)
    assert nested, "the nested bash -c blocks were not found"
    assert not [line for line in nested if "`" in line], nested


def test_ci_proves_a_planted_gh_api_host_does_not_survive_to_the_next_session() -> None:
    """#190: the one file the sweep edits rather than removes. `~/.config/gh/hosts.yml` has to
    survive -- it is the credential state #151 pinned and #173 kept -- while the `api_host` a
    session can leave in it re-points `gh` on an ordinary core command, `gh repo clone` among
    them, which is how issuebot builds the next session's workspace. Two-sided like the git half
    above: the plant is shown re-pointing `gh` before the sweep, so a `gh` that stopped reading
    the key could not pass this as a no-op. And the credential has to come through the edit,
    which is the whole reason it is an edit."""
    assert "api_host: 127.0.0.1" in CI
    assert "before=$(sudo -n -H -u agent gh api user 2>&1 || true)" in CI
    assert 'echo "the planted api_host did not re-point gh: $before" >&2; exit 1' in CI
    assert "after=$(sudo -n -H -u agent gh api user 2>&1 || true)" in CI
    assert 'echo "gh is still re-pointed after the sweep: $after" >&2; exit 1' in CI
    assert (
        'test -z "$(sudo -n -H -u agent gh config get -h github.com api_host 2>/dev/null || true)"'
    ) in CI
    # The file stays, the credential in it stays, and the steering key is gone.
    assert "test -f /home/agent/.config/gh/hosts.yml" in CI
    assert "grep -q gho_KEEPTHISCREDENTIAL0123456789012345 /home/agent/.config/gh/hosts.yml" in CI
    assert "! grep -q api_host /home/agent/.config/gh/hosts.yml" in CI
    assert "! grep -q git_protocol /home/agent/.config/gh/hosts.yml" in CI
    assert 'test "$(sudo -n -H -u agent gh config get -h github.com git_protocol)" = https' in CI


# The `docker` job step that plants a previous session's home and proves the sweep clears it.
SWEEP_STEP = "a session's config, shell profile, tool config and gh extensions do not survive"


def _docker_step(name: str) -> str:
    """The ``run:`` script of one ``docker`` job step, by name."""
    for step in yaml.safe_load(CI)["jobs"]["docker"]["steps"]:
        if step.get("name") == name:
            return str(step.get("run") or "")
    raise AssertionError(f"no docker job step named {name!r}")


def test_ci_plants_the_hosts_yml_exactly_once() -> None:
    """The plant the sweep step asserts against has to be the one the shell is left holding.

    #186 and #190 each added a ``hosts.yml`` plant to this step, on separate branches and in
    different positions. Neither diff touched the other's line, so git merged both with no
    conflict and the second ``>`` truncated the first: what reached the sweep carried no
    ``api_host``, no ``git_protocol`` and none of the sentinel credential, while three
    assertions further down the same step read exactly those keys back. The step could only
    have failed, and for a while on ``main`` it would have.

    Nothing reported it, for two reasons at once. Actions had been declining to run these jobs
    since 2026-09-09, so no ``docker`` job executed the step; and every assertion here pinned a
    *substring of the whole file*, where ``"api_host: 127.0.0.1" in CI`` is as true of a
    clobbered plant as of a live one.

    So this is the one thing the others cannot express: how many writes there are, and which is
    last. #189's merge resolution removed the stale plant, which is why this reads as a guard
    rather than a fix -- and a guard is what was missing, since the way the two plants met was
    an ordinary clean merge of two branches that were each correct alone.
    """
    run = _docker_step(SWEEP_STEP)
    writes = [
        line.strip()
        for line in run.splitlines()
        if "printf" in line and ">" in line and "/home/agent/.config/gh/hosts.yml" in line
    ]
    assert len(writes) == 1, f"{len(writes)} hosts.yml plants; the last one wins: {writes}"
    plant = writes[0]
    # What the step's own assertions require of the file the sweep is handed: the credential
    # that has to survive the key-level edit, and the two steering keys that edit has to take.
    for key in (
        "gho_KEEPTHISCREDENTIAL0123456789012345",
        "api_host: 127.0.0.1",
        "git_protocol: ssh",
    ):
        assert key in plant, f"the surviving plant does not carry {key!r}: {plant}"
    # And well-formed enough for gh to run at all: it refuses a host entry it cannot migrate,
    # so a gh that never reached its alias expansion or its extension dispatch would pass the
    # other halves of this step for the wrong reason.
    assert "oauth_token" in plant and "user: nobody" in plant, plant


def test_ci_asks_the_images_own_gh_which_keys_this_position_carries() -> None:
    """The other half of #190, and what lets the edit be a denylist at all.
    `GH_HOSTS_STEERING_KEYS` is `gh`'s own configuration surface -- every key `gh config`
    manages, which is what `hosts.yml` can carry and what `gh` resolves out of it host-level --
    and that is a measurement of somebody else's tool, which goes stale on their release
    schedule rather than ours. So CI re-takes it on every pull request, off gh's own advertised
    key list rather than a list hard-coded here, and fails when gh advertises a key the sweep
    does not name.

    The `set` half carries a value each key accepts, which is most of that measurement and
    the easy thing to get wrong: `gh config set` validates the enum-valued keys, so a probe
    passing a placeholder is refused for eleven of the sixteen -- and a `|| true` would report
    only five free-form ones and call that the closed set. No `|| true`, so a set refused
    for anything but the one reason below fails the step.

    That reason is the rest of the measurement, and #231 is why it exists: `clipboard`, added
    by gh 2.101.0, is the first key gh declines to write host-level at all (`--host cannot be
    used when setting clipboard`), and it is in the sweep list anyway because `hosts.yml` can
    carry it and gh resolves a planted value from it ahead of the hostname-less lookup;
    `refresh_log_path`, added by 2.107.0, is the second. So the step collects the keys gh
    declines -- from gh own refusal, not from a name hard-coded here -- subtracts exactly those
    from the `written` comparison, and then proves each one by planting it and reading it back.
    Without that last half the equality below would have had to slacken to a subset, which is
    the check that notices a key moving to config.yml."""
    assert "every gh config key is named by the hosts.yml sweep, and gh resolves them there" in CI
    assert 'keys=$(gh config --help | sed -n "s/^- .\\([a-z_]*\\).:.*/\\1/p")' in CI
    assert "from issuebot.agent.runas import GH_HOSTS_STEERING_KEYS" in CI
    assert "advertised = set(sys.argv[1].split())" in CI
    assert "unnamed = advertised - set(GH_HOSTS_STEERING_KEYS)" in CI
    # The `set` half, with a value per key and no `|| true` to swallow a refusal.
    assert "gh config set -h github.com $key $value" in CI
    assert "gh config set -h github.com $key $value || true" not in CI
    # The one refusal that is an answer: recognised by what gh says, and re-raised otherwise.
    # The default branch is pinned by its own message rather than by `exit 1`, which three
    # unrelated steps in this file already contain -- pinning that would let the branch be
    # deleted whole, which is exactly the `|| true` the line above forbids, with this test
    # still green.
    assert '*"cannot be used when setting"*) refused="$refused $key" ;;' in CI
    assert 'echo "gh config set -h github.com $key $value failed, and not over --host"' in CI
    # Equality, not a subset: a subset check cannot notice a key gh moved back to config.yml,
    # which is half of what the list claims. `refused` is collected at runtime from gh's own
    # refusals, so a gh that starts writing `clipboard` and `refresh_log_path` host-level leaves
    # it empty and the equality then holds over all sixteen -- which is the right answer, the
    # list being unchanged. What lapses in that world is the read-back proof below, since it
    # iterates `refused`: the keys would be back to being justified by what gh writes, which is
    # what the comparison on this line measures.
    assert "if written != named - refused:" in CI
    assert "if advertised - written - refused:" in CI
    # And each declined key proved by what gh reads back, which is why it is in the list. The
    # two lookups are compared against each other and not against a literal, so this holds for
    # the next declined key whatever gh defaults it to: four of the sixteen default to
    # `disabled`, and a literal would fail on those without the sweep being wrong at all.
    assert "for key in $refused; do" in CI
    assert "before=$(gh config get $key)" in CI
    assert 'if [ "$(gh config get -h github.com $key)" != "$planted" ]; then' in CI
    assert 'if [ "$(gh config get $key)" != "$before" ]; then' in CI
    assert 'test "$(gh config get $key)" != disabled' not in CI
    # And the extraction must not shrink silently when a help line is reformatted. The floor
    # tracks the count it guards: thirteen keys until 2.101.0 added `clipboard`, fourteen until
    # 2.103.0 added `expiring_credentials`, fifteen until 2.107.0 added `refresh_log_path`,
    # sixteen since.
    assert 'test "$(printf "%s\\n" "$keys" | wc -l)" -ge 16' in CI
    # And git_protocol by what gh resolves rather than by what it writes.
    assert 'test "$(gh config get -h github.com git_protocol)" = ssh' in CI
    assert 'test "$(gh config get git_protocol)" = https' in CI


def test_the_dashboard_is_a_third_account_that_cannot_invoke_sudo() -> None:
    """The ``web`` service takes HTTP from a browser and needs no privilege transition, so it
    runs as an account that is not the worker's (#102): outside group ``issuebot``, which is
    the only group the ``4750`` sudo binary is executable by, and with no shell to log in to."""
    assert "useradd --create-home --uid 1002 --shell /usr/sbin/nologin web" in DOCKERFILE
    # 0750 for the two homes no pool loop touches; every session account's is 0700 above, since
    # the worker is a member of each of their groups and of none of these.
    assert "chmod 0750 /home/issuebot /home/web" in DOCKERFILE
    # No line adds it to the worker's group, in any of the spellings that could (CI's `id -Gn`
    # is the invariant itself), and the one rule still names the worker alone.
    assert not re.search(
        r"usermod\b.*\bweb\b|useradd\b.*(?:-G|--groups)\b.*\bweb\b"
        r"|gpasswd\b.*\bweb\b|adduser\b.*\bweb\b",
        DOCKERFILE,
    )
    assert re.findall(r"'(\w+) ALL=\(%?\w+\) NOPASSWD: ALL'", DOCKERFILE) == ["issuebot"]
    # The image's default account stays the worker's: compose is where the web selects its own.
    assert re.findall(r"^USER (\S+)$", DOCKERFILE, re.M) == ["issuebot"]


def test_compose_runs_the_web_as_its_own_account_and_the_worker_as_the_images() -> None:
    assert SERVICES["web"]["user"] == "web"
    # The worker needs the image's `USER issuebot` -- the sudo rule is its -- so it names none;
    # the two services that need no privilege transition at all name accounts of their own.
    assert [name for name, service in SERVICES.items() if "user" in service] == ["egress", "web"]


def test_the_proxy_is_a_fourth_account_with_nothing_of_the_workers() -> None:
    """#126: the proxy container is the one process with a route to the open internet, so it
    runs as an account that can reach nothing else in the image."""
    assert "useradd --create-home --uid 1003 --shell /usr/sbin/nologin egress" in DOCKERFILE
    assert "chmod 0750 /home/issuebot /home/web /home/egress" in DOCKERFILE
    # Nothing puts it in the worker's group (the one the 4750 sudo binary is executable by) or
    # in `agents` (the one the single sudo rule names).
    assert not re.search(
        r"usermod\b.*\begress\b|useradd\b.*(?:-G|--groups)\b.*\begress\b"
        r"|gpasswd\b.*\begress\b|adduser\b.*\begress\b",
        DOCKERFILE,
    )
    assert SERVICES["egress"]["user"] == "egress"
    assert SERVICES["egress"]["command"] == ["egress", "--bind", "0.0.0.0", "--port", "3128"]
    assert SERVICES["egress"]["profiles"] == ["worker"]
    # No volume, no workspace, no credential: a host name off a CONNECT line is all it reads.
    assert "volumes" not in SERVICES["egress"]
    assert list(SERVICES["egress"]["environment"]) == ["ISSUEBOT_EGRESS_ALLOW"]


def test_the_worker_has_no_route_off_the_host_but_the_proxy() -> None:
    """The network half of #126, which is what makes the proxy unavoidable rather than
    advisory: Docker gives a container on internal networks alone no default route."""
    networks = yaml.safe_load(COMPOSE)["networks"]
    assert sorted(SERVICES["worker"]["networks"]) == ["egress", "issuebot-internal"]
    assert networks["egress"]["internal"] is True
    # `internal` removes the default route and not the host, which still answers at the
    # network's first address (2026-09-29); isolated gateway mode gives the bridge no address
    # at all, so the host is simply not on the network.
    assert networks["egress"]["driver_opts"] == {
        "com.docker.network.bridge.gateway_mode_ipv4": "isolated",
        "com.docker.network.bridge.gateway_mode_ipv6": "isolated",
    }
    # The shared one is external, so its `--internal` and the same option are the operator's
    # to pass and cannot be asserted here -- compose rejects any other attribute beside
    # `external`. The README says so, `validate` probes for a route round the proxy, and its
    # `gateway` line for the host answering at the gateway.
    assert networks["issuebot-internal"] == {"external": True}
    assert ISOLATED_NETWORK_RECIPE in (ROOT / "README.md").read_text()
    # The proxy is the only service with a leg on each side.
    assert sorted(SERVICES["egress"]["networks"]) == ["egress", "outside"]
    assert not (networks["outside"] or {}).get("internal")
    assert [
        name for name, service in SERVICES.items() if "outside" in (service.get("networks") or [])
    ] == ["egress"]
    # The hub's database is on both: `issuebot` for the dashboard and its published port,
    # `issuebot-internal` for the worker.
    assert sorted(SERVICES["db"]["networks"]) == ["issuebot", "issuebot-internal"]
    assert SERVICES["web"]["networks"] == ["issuebot"]


_UNITS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}


def _seconds(duration: str) -> float:
    """A compose duration (`30s`, `1m30s`, `500ms`) as seconds.

    `ms` is matched before `m`, which is the whole subtlety: read left to right, `500ms` is
    otherwise 500 minutes.
    """
    total = 0.0
    for number, unit in re.findall(r"(\d+(?:\.\d+)?)(ms|[smh])", str(duration)):
        total += float(number) * _UNITS[unit]
    assert total > 0, f"unparsed compose duration: {duration!r}"
    return total


def test_the_worker_waits_for_the_proxy_it_has_no_route_without() -> None:
    """#126: `docker compose run --rm worker validate` is the README's step 2, and it runs
    before anything is up. The worker is on internal networks alone, so without the proxy
    started first it has no GitHub, no Anthropic and a failing `validate` rather than a
    degraded one -- and `run` starts only the service named and its dependencies.

    `egress` is project-local and in the same profile, so compose can order it; the database
    deliberately has no such entry, since it may live in another checkout's project.
    """
    assert SERVICES["worker"]["depends_on"] == {"egress": {"condition": "service_healthy"}}
    # Waiting on health means the health check has to become healthy promptly, or the first
    # `compose run` sits through a whole interval before its first probe -- so the start
    # interval has to be meaningfully shorter than the steady-state one, not merely present.
    health = SERVICES["egress"]["healthcheck"]
    assert _seconds(health["start_interval"]) < _seconds(health["interval"])
    # And the start period has to be short enough that a proxy which can never pass still
    # reaches `unhealthy` quickly, since failures in it do not count against `retries`.
    assert _seconds(health["start_period"]) <= 10
    # An older engine rejects `start_interval` outright, so the floor is a documented one --
    # and since 2026-09-29 it is the isolated-gateway option's (28.0), which 27 rejects and 25
    # and 26 drop silently, leaving the host reachable while the docs say it is not.
    assert "Engine 28.0 or newer" in (ROOT / "README.md").read_text()


def test_the_worker_points_every_client_at_the_proxy() -> None:
    """Both cases of all three names: curl deliberately ignores an upper-case ``HTTP_PROXY``,
    while other clients read only the upper-case spelling."""
    environment = SERVICES["worker"]["environment"]
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        assert environment[name] == "http://egress:3128"
    for name in ("NO_PROXY", "no_proxy"):
        assert "db" in environment[name].split(",")
    assert set(PROXY_ENV_NAMES) <= set(environment)


def test_ci_proves_a_session_reaches_github_and_nothing_else() -> None:
    assert ISOLATED_NETWORK_RECIPE in CI
    assert "a session reached a host off the egress allow-list" in CI
    assert "a session left the container without the proxy" in CI
    # Both halves in one step, since either alone proves nothing: a proxy that filters is no
    # bound while there is a route round it, and a closed route is no use if GitHub is closed
    # with it.
    assert "curl -sS -o /dev/null --max-time 30 https://example.com/" in CI
    assert '--noproxy "*"' in CI
    assert "gh api rate_limit --jq .rate.limit" in CI
    # The plain client asserts the tunnel, not the status: it has no token, so with -f it
    # failed whenever the runner's address had spent GitHub's unauthenticated limit.
    assert "curl -sS -o /dev/null --max-time 30 https://api.github.com/" in CI
    # The dashboard's published port still answers, which `db`'s second network could break.
    assert "curl -fsS -o /dev/null http://127.0.0.1:8080/healthz" in CI


def test_no_ci_script_handed_to_a_container_closes_its_own_quote() -> None:
    """Each script CI runs inside a container is one single-quoted argument to `-c` or `-lc`,
    so an apostrophe in it -- in a comment as readily as in a command -- ends the argument
    there, and the runner's own shell runs the rest. That failed #269 with a 127 (the hub
    probe looked for the image's venv on the runner), but it need not fail: moved to the
    runner, `curl https://api.github.com/` passes and proves nothing about the egress
    proxy. The `'"'"'` escape is the one way in, and is spelled out where it is used.
    """
    lines = CI.splitlines()
    blocks = 0
    i = 0
    while i < len(lines):
        if lines[i].endswith(" '") and lines[i].count("'") % 2 == 1:
            j = next(k for k in range(i + 1, len(lines)) if lines[k].strip() == "'")
            for k in range(i + 1, j):
                stray = lines[k].replace("'\"'\"'", "")
                assert "'" not in stray, f"ci.yml line {k + 1} ends the quoted script: {stray!r}"
            blocks += 1
            i = j
        i += 1
    # The walk finds the scripts at all, the egress step's among them.
    assert blocks >= 10
    assert "--entrypoint bash worker -lc '\n" in CI


def test_ci_proves_a_session_cannot_reach_the_runner_itself() -> None:
    """The runtime half of the isolated gateway (#251). Every other assertion about it in this
    module is a string -- the option in `compose.yaml`, the recipe in the README and in `CI` --
    and an engine that accepted the option and ignored it would satisfy all of them while
    leaving the host at the first address of both of the worker's networks. So CI puts a
    listener on the runner and asks two containers about it.
    """
    assert 'python3 -m http.server "$port" --bind 0.0.0.0' in CI
    # The control is a network created the way the README's step 1 says not to -- `--internal`
    # and no gateway mode -- so the one thing that differs from the worker's networks is the
    # option under test. Without it, a probe that could not connect to anything would pass.
    assert "docker network create --internal ci-gateway-plain" in CI
    assert re.search(r"--network ci-gateway-plain .*\n.*/probe\.py \"\$port\" open", CI)
    assert re.search(r"docker compose run .*--user agent .*\n.*/probe\.py \"\$port\" closed", CI)
    assert "the listener did not answer at a plain bridge's first address" in CI
    assert "a plain bridge's own address has a PTR" in CI
    assert "a session reached a service on the runner at" in CI
    # The probe asks about the address `validate` asks about, and asks it the way `validate`
    # does: the shipped lookup, which since #260 sends its own PTR query to `127.0.0.11:53`
    # under the socket's own deadline.
    assert "from issuebot.cli import _embedded_ptr, gateway_candidates" in CI
    assert "name = _embedded_ptr(address)" in CI
    # And the PTR half of the check is read off a real session against Docker's own resolver,
    # not a stub: `validate`'s `gateway` line has to be the proof rather than the canary.
    assert "docker compose run --rm --no-deps --user agent worker validate" in CI
    assert (
        "grep -q '^\\[ OK \\] gateway: .* is isolated (first address is ' "
        "/tmp/gateway-validate.txt" in CI
    )
    # Both directions: the line carries one clause per network, so a grep for the isolated
    # wording alone would pass on a detail that proved `egress` and hedged about the shared
    # network -- which is the shape a shared network created without the options produces.
    assert "grep -q '^\\[ OK \\] gateway: .*canary, not a proof' /tmp/gateway-validate.txt" in CI
    # A typo'd expectation falls into no arm at all, rather than into the weaker one.
    assert 'sys.exit(f"unknown expectation {expect!r}")' in CI
    # And the listener is known to be alive on both sides of the probe that must not reach it.
    assert "the listener exited before it answered" in CI


def test_ci_proves_the_dashboards_account_the_way_it_proves_the_sessions() -> None:
    assert "--user web --entrypoint sudo issuebot:ci -n -u agent id -u" in CI
    assert "--user agent --entrypoint sudo issuebot:ci -n -u agent id -u" in CI
    assert 'test "$(docker run --rm --user web --entrypoint id issuebot:ci -u)" = 1002' in CI
    assert "test ! -x /usr/bin/sudo" in CI
    # The app is started under it for real, as far as a database it has none of.
    assert "docker run --rm --user web -e ISSUEBOT_WEB_PASSWORD=ci-only" in CI
    # With a database named, since `not configured` shares the prefix and is printed before
    # any attempt: the grep has to see the refused connection.
    assert "-e DATABASE_URL=postgresql://issuebot@127.0.0.1:1/issuebot" in CI
    assert "grep -q '^\\[FAIL\\] database: cannot connect: ' /tmp/web-start.txt" in CI
    # Under `set -e` only the last command of an AND list is enforced, so the sandbox scripts
    # keep one `test` per line.
    assert not re.search(r"^\s*test .* && test ", CI, re.M)
    # And the compose side: the service selects the account rather than inheriting the image's.
    assert 'jq -r .services.web.user)" = web' in CI


def test_the_python_toolchain_is_off_by_default_and_reaches_both_kinds_of_shell() -> None:
    """``uv`` is the third optional toolchain, beside the PostgreSQL server (#62) and node
    (#64), and it is built the same way: empty is the default, so the image keeps exactly the
    contents it has without the argument, and a deployment whose target repository is a Python
    project sets ``ISSUEBOT_UV_VERSION``.

    Both paths are needed for the same reason node needs both. The ``ENV`` covers a session's
    own ``claude`` tools, and the ``profile.d`` line covers the hooks, which run under
    ``bash -lc`` -- and Debian's ``/etc/profile`` *overwrites* ``PATH`` for a login shell, so
    the ``ENV`` alone would leave ``after_create``'s ``uv sync`` looking for a binary that is
    on the image's own ``PATH`` and not on the one it was handed.
    """
    assert 'ARG UV_VERSION=""' in DOCKERFILE
    assert "${UV_VERSION:+/opt/uv/bin:}" in DOCKERFILE
    # The whole `printf` run, so that the `PATH` line stays tied to *this* file: two loose
    # substrings would still pass with it written into `issuebot-node.sh`.
    assert UV_PROFILE_SCRIPT in DOCKERFILE
    # Asserted at build for the reason `initdb --version` and `node --version` are: a moved
    # download or a renamed asset has to fail the build, not the first session that runs it.
    assert "/opt/uv/bin/uv --version" in DOCKERFILE
    # The checksum comes from the release's own .sha256, so a tarball that is not the one
    # astral published fails the build rather than being installed.
    assert "sha256sum -c uv.sha256" in DOCKERFILE


def test_the_uv_profile_states_no_link_mode_now_the_cache_is_on_the_volume() -> None:
    """#161 defaulted uv's link mode to ``copy``, because uv's cache was under
    ``$HOME/.cache/uv`` -- in the container's own writable layer -- while the venv it builds is
    ``<workspace>/.venv`` on the mounted volume, and a hardlink cannot cross the two. Every
    ``uv sync`` fell back to a full copy and warned three lines about it on the stderr of
    ``after_create``, the first hook of every session.

    #164 removed the reason instead: the worker puts the cache on the workspaces volume, one
    directory per session account (``agent/uvcache.py``), and hands it to every hook and every
    turn as ``UV_CACHE_DIR``. One filesystem, so uv's own default -- hardlink -- is what works,
    and a ``copy`` default written into the image would now be the one thing stopping it. So
    the profile script is the ``PATH`` line and nothing else, and the runtime stage states
    nothing about the link mode at all.

    A deployment that does want ``copy`` back still has both of #161's routes, unchanged:
    ``uv sync --link-mode=copy`` in the hook line, or ``UV_LINK_MODE=copy`` in an
    ``.issuebot/env`` written from ``before_run``. Neither ``UV_LINK_MODE`` nor
    ``UV_CACHE_DIR`` is in ``PASSTHROUGH_NAMES`` or ``PROTECTED_ENV_NAMES``, which is what
    makes that file the override.
    """
    assert UV_PROFILE_SCRIPT in DOCKERFILE
    # Not a line of the runtime stage mentions it any more: every remaining occurrence is a
    # comment. (The *builder* stage sets it for itself, over the buildkit cache mount, and is a
    # different image.)
    runtime = DOCKERFILE.split("AS runtime", 1)[1]
    mentions = [line.strip() for line in runtime.splitlines() if "UV_LINK_MODE" in line]
    assert mentions, "the reasoning for not setting it belongs in the file"
    assert all(line.startswith("#") for line in mentions)
    # And the same on the image CI actually builds: the opt-in build states nothing, while a
    # value handed in still arrives, which is the `.issuebot/env` route.
    assert (
        'toolchain="$(docker run --rm --entrypoint bash issuebot:ci-toolchain'
        ' -lc \'echo ${UV_LINK_MODE-}\')"\n          test -z "$toolchain"' in CI
    )
    assert (
        "docker run --rm -e UV_LINK_MODE=hardlink --entrypoint bash issuebot:ci-toolchain"
        " -lc 'echo ${UV_LINK_MODE-}'" in CI
    )


def test_the_uv_cache_sits_on_the_volume_that_outlives_the_container() -> None:
    """Half of what #164 is for: a cache in the container's own writable layer is discarded on
    every ``docker compose up -d worker``, so the next session re-downloads it from PyPI.

    The worker keeps it at ``<workspace.root>/.uv-cache/<account>``, and the default root is
    ``/workspaces`` -- which compose mounts from a *named* volume rather than binding or
    tmpfs'ing, so recreating the container remounts the same cache. That is the whole claim,
    and it rests on those three facts together.
    """
    assert Settings.model_validate({"github": {"repo": "o/r"}}).workspace.root == Path(
        "/workspaces"
    )
    assert 'VOLUME ["/workspaces"]' in DOCKERFILE
    assert "workspaces:/workspaces" in SERVICES["worker"]["volumes"]
    volumes = yaml.safe_load(COMPOSE)["volumes"]
    assert "workspaces" in volumes and not volumes["workspaces"]


def test_compose_offers_the_python_toolchain_to_the_worker_alone() -> None:
    """Like the other two: the worker runs the sessions, and the web service builds from the
    same context without it, since the dashboard runs no session and would otherwise carry the
    binaries twice."""
    assert 'UV_VERSION: "${ISSUEBOT_UV_VERSION:-}"' in COMPOSE
    assert "UV_VERSION" not in yaml.safe_dump(SERVICES["web"])


def test_ci_proves_uv_answers_on_both_paths_in_the_toolchain_image() -> None:
    """The opt-in image is built once with every toolchain argument set (#62, #64), and each
    one must answer on its own ``PATH`` and in a login shell. ``uv`` joins that build rather
    than earning one of its own: the checks are about what is on ``PATH`` and under which uid,
    not about the arguments interacting.
    """
    assert "UV_VERSION=" in CI
    assert "docker run --rm --entrypoint uv issuebot:ci-toolchain --version" in CI
    # And the other half of "off by default": the *default* build must carry none of it, which
    # is the assertion that would catch a COPY --from placed outside the argument's guard.
    assert "for tool in initdb node npm uv pwsh; do" in CI
    assert "command -v initdb && command -v node && command -v npm && command -v uv" in CI


def test_the_powershell_toolchain_is_off_by_default_and_reaches_both_kinds_of_shell() -> None:
    """``pwsh`` is the fourth optional toolchain, beside the PostgreSQL server (#62), node
    (#64) and uv (#128), and it is built the same way: empty is the default, so the image
    keeps exactly the contents it has without the argument, and a deployment whose target
    repository is a PowerShell project sets ``ISSUEBOT_PWSH_VERSION``.

    Both paths are needed for the reason uv needs both. The ``ENV`` covers a session's own
    ``claude`` tools, and the ``profile.d`` line covers the hooks, which run under
    ``bash -lc`` -- and Debian's ``/etc/profile`` *overwrites* ``PATH`` for a login shell, so
    the ``ENV`` alone would leave a hook's ``pwsh`` looking for a binary that is on the
    image's own ``PATH`` and not on the one it was handed.
    """
    assert 'ARG PWSH_VERSION=""' in DOCKERFILE
    assert "${PWSH_VERSION:+/opt/powershell/bin:}" in DOCKERFILE
    # The whole `printf`, so that the `PATH` line stays tied to *this* file: two loose
    # substrings would still pass with it written into `issuebot-uv.sh`.
    assert (
        "printf 'PATH=\"/opt/powershell/bin:$PATH\"\\n' > /etc/profile.d/issuebot-pwsh.sh"
        in DOCKERFILE
    )
    # Asserted at build for the reason `initdb --version`, `node --version` and `uv --version`
    # are: a moved download or a renamed asset has to fail the build, not the first session
    # that runs the target repository's suite.
    assert "/opt/powershell/bin/pwsh --version" in DOCKERFILE
    # The checksum comes from the release's own `hashes.sha256` beside the tarball, so an
    # archive that is not the one Microsoft published fails the build rather than being
    # installed. That file is UTF-16, and `sha256sum -c` reads bytes: without the transcode
    # every line is unparseable and the check passes over an empty list of digests, which is
    # the failure mode worth pinning -- it is silent.
    assert "iconv -f UTF-16 -t UTF-8" in DOCKERFILE
    assert "sha256sum -c --ignore-missing hashes.sha256" in DOCKERFILE


def test_the_icu_runtime_rides_on_the_powershell_guard() -> None:
    """.NET reads globalization data from ICU, and the base image carries none: without it
    ``pwsh`` falls back to invariant mode, where ``"{0:N2}"`` stops grouping and a suite that
    formats numbers or compares strings by culture quietly changes its answers.

    So the package is installed *inside* the ``PWSH_VERSION`` guard -- an image built without
    the argument carries no ICU either, which is what "off by default" has to mean for the
    whole arm and not just the tarball -- and it is resolved by name rather than pinned,
    because the package is named after the ABI (``libicu76`` on trixie) and a ``PYTHON_IMAGE``
    bump to the next Debian renames it.
    """
    runtime = DOCKERFILE.split("AS runtime", 1)[1]
    stanza = runtime.split('ARG PWSH_VERSION=""', 1)[1].split("\n    fi", 1)[0]
    assert "apt-cache --names-only search '^libicu[0-9][0-9]*$'" in stanza
    mentions = [
        line
        for line in runtime.splitlines()
        if "libicu" in line and not line.strip().startswith("#")
    ]
    assert mentions and all(line in stanza for line in mentions)


def test_compose_offers_the_powershell_toolchain_to_the_worker_alone() -> None:
    """Like the other three: the worker runs the sessions, and the web service builds from the
    same context without it, since the dashboard runs no session and would otherwise carry a
    180 MB runtime twice."""
    assert 'PWSH_VERSION: "${ISSUEBOT_PWSH_VERSION:-}"' in COMPOSE
    assert "PWSH_VERSION" not in yaml.safe_dump(SERVICES["web"])


def test_ci_proves_pwsh_answers_on_both_paths_and_at_a_session_account() -> None:
    """``pwsh`` joins the one opt-in build rather than earning its own, for the reason uv did:
    the checks are about what is on ``PATH`` and under which uid, not about the arguments
    interacting.

    And it runs a script as ``agent``, which is the half ``--version`` cannot prove. ``pwsh``
    writes a history file and a module cache under ``$HOME`` on first use, so a session
    account whose home it cannot write is a suite that fails at the session's uid and nowhere
    else -- the same shape as the ``npm ci`` fixture (#64), which exists for ``$HOME/.npm``.
    """
    assert "PWSH_VERSION=" in CI
    assert "docker run --rm --entrypoint pwsh issuebot:ci-toolchain --version" in CI
    assert "command -v pwsh" in CI
    assert "docker run --rm --user agent -v /tmp/pwsh-smoke:/pwsh-smoke:ro" in CI
    # And the other half of "off by default": the *default* build must carry none of it.
    assert "for tool in initdb node npm uv pwsh; do" in CI
