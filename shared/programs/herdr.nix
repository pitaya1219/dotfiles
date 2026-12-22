{ config, pkgs, lib, ... }:

let
  # herdr starts every pane's default_shell the same way, including the one
  # it types `<agent> --resume <id>` into on agent-session restore (source:
  # start_pending_agent_resume in herdrdev/herdr's src/app/agent_resume.rs).
  # Wrapping default_shell itself, rather than relying on direnv's bash
  # PROMPT_COMMAND hook, makes the .envrc load happen deterministically
  # before that resume keystroke lands, and keeps working if default_shell
  # ever moves off bash.
  direnvShell = pkgs.writeShellScriptBin "herdr-direnv-shell" ''
    # Unlike the bash PROMPT_COMMAND hook, `direnv exec` treats a blocked
    # (not yet `direnv allow`ed) or erroring .envrc as fatal and refuses to
    # run the wrapped command at all. Probe with a no-op first so a blocked
    # .envrc degrades to a plain shell instead of killing the pane outright.
    if ${pkgs.direnv}/bin/direnv exec . true; then
      exec ${pkgs.direnv}/bin/direnv exec . ${pkgs.bashInteractive}/bin/bash "$@"
    fi
    exec ${pkgs.bashInteractive}/bin/bash "$@"
  '';

  # Named in ~/.agent/conventions.md, so every agent can rename its own tab.
  # Lives here rather than in its own module because it is a herdr helper with
  # no meaning anywhere else — it exits silently when HERDR_ENV is unset.
  tabName = pkgs.writeShellApplication {
    name = "herdr-tab-name";
    runtimeInputs = [ pkgs.herdr pkgs.jq ];
    text = builtins.readFile ../../tools/herdr-tab-name/herdr-tab-name.sh;
  };

  # The other half of agent-session restore: herdr only replays panes whose
  # agent it ships a resume command for, which leaves Vibe behind. This plugin
  # picks those up from its [[startup]] hook — see the script for why that is
  # the only event a restore is visible through.
  vibeResumePlugin = pkgs.runCommand "herdr-vibe-resume-plugin" { } ''
    mkdir -p "$out"
    cp ${../../tools/herdr-vibe-resume/vibe-resume.py} "$out/vibe-resume.py"
    substitute ${../../tools/herdr-vibe-resume/herdr-plugin.toml} "$out/herdr-plugin.toml" \
      --subst-var-by python3 ${pkgs.python3}/bin/python3
  '';

  # herdr announces a closed tab by id alone, so this plugin watches the open
  # tabs from its [[startup]] hook and keeps the layout and agent sessions of
  # whichever one closes; its restore action reopens the last of them.
  restoreTabPlugin = pkgs.runCommand "herdr-restore-tab-plugin" { } ''
    mkdir -p "$out"
    cp ${../../tools/herdr-restore-tab/restore-tab.py} "$out/restore-tab.py"
    substitute ${../../tools/herdr-restore-tab/herdr-plugin.toml} "$out/herdr-plugin.toml" \
      --subst-var-by python3 ${pkgs.python3}/bin/python3
  '';

  # The theme picker saves by editing config.toml in place, which a read-only
  # store symlink refuses. Merged in instead of linked, so whatever herdr
  # writes back survives a rebuild; see lib/merged-config.nix.
  mergedConfig = import ../../lib/merged-config.nix { inherit config lib pkgs; };
in
{
  home.packages = [ direnvShell tabName ];

  xdg.configFile."herdr/config.toml".enable = lib.mkForce false;

  programs.herdr = {
    enable = true;
    # herdrdev/herdr tracked at master (see the flake input), not the version
    # nixpkgs/home-manager bundles: herdr-mirror needs the preview-only
    # terminal-session-stream API (2026-06-30+).
    package = pkgs.herdr;
    settings = {
      onboarding = false;

      # Must live under [terminal]: a top-level default_shell is silently
      # ignored by the running server (`herdr server reload-config` reports
      # "unknown config key default_shell").
      #
      # Absolute store path, not the bare name: the running server's own
      # PATH carries a literal, unexpanded "~/.nix-profile/bin" entry, so a
      # bare "herdr-direnv-shell" fails pane spawns with "No viable
      # candidates found in PATH" even though the binary is on disk.
      terminal = {
        default_shell = "${direnvShell}/bin/herdr-direnv-shell";
      };

      update = {
        # Nix owns the binary, so `herdr update` cannot write over it and the
        # background check would only ever nag. Bump the flake input instead.
        version_check = false;
      };

      ui = {
        # Order the sidebar by which agent needs attention rather than by
        # workspace, so a blocked agent surfaces without scanning the list.
        agent_panel_sort = "priority";

        # Herdr's only lever against clipboard churn: a drag or double-click
        # stays selected until Ctrl+C instead of overwriting the system
        # clipboard on the way past. Copy mode's y still writes the clipboard —
        # herdr has no paste buffer of its own to yank into.
        copy_on_select = false;

        # In-app toasts rather than the OS notification service: they render
        # the same wherever the TUI is attached, including over SSH. Being away
        # from the terminal is already covered by scripts/matrix-notify.sh.
        toast.delivery = "herdr";

        # $session is not a built-in token. It carries the agent's own session
        # id (first 8 chars) and is fed by scripts/herdr-agent-report.py
        # from the Claude Code and Vibe hooks — with no reporter running, the
        # token renders empty.
        sidebar.agents.rows = [
          [ "state_icon" "workspace" "tab" ]
          [ "agent" "$session" ]
        ];
      };

      keys = {
        # Unbound by default. Jumps straight to the nth sidebar row, which is
        # the counterpart to prefix+o (jump to the pane a notification came
        # from) when the agent you want is not the one that just fired.
        focus_agent = "prefix+alt+1..9";

        # Unbound in 0.8.0; upstream made prefix+[ the built-in default in
        # 0.8.2. Setting it here keeps the tmux chord working either side of a
        # flake bump.
        copy_mode = "prefix+[";

        command = [
          # Resuming a past agent session is the one thing herdr has no entry
          # point for: [[keys.command]] runs a fixed string with no argument
          # prompt, and neither the workspace picker nor `goto` accepts rows
          # from outside herdr. agent-open supplies the picker itself, over the
          # mirrored hosts below as well as this one — a remote row's tab is
          # opened by that host's herdr, so it arrives back here through the
          # same mirror rather than needing an entry point of its own.
          { key = "prefix+alt+r"; type = "popup"; command = "agent-open"; width = "90%"; height = "80%"; description = "Resume an agent session"; }

          # A chord per agent would be three chords to remember, so --new asks
          # which one instead. The list is short enough that the common case is
          # still the chord and one keypress. `agent-open --new <agent>` skips
          # the question for anyone who would rather bind a chord after all.
          { key = "prefix+alt+a"; type = "popup"; command = "agent-open --new"; width = "40%"; height = "30%"; description = "Start a new agent session"; }

          # The shelf is the resume list cut down to sessions marked as having
          # more to do (see the shelf section of tools/agent-open). k keeps the
          # focused pane's session on it; shift+o opens it. Neither chord uses
          # alt, so both work from the droid-profile terminals too.
          { key = "prefix+shift+k"; type = "shell"; command = "agent-open --shelve"; description = "Keep this session on the shelf"; }
          { key = "prefix+shift+o"; type = "popup"; command = "agent-open --shelf"; width = "90%"; height = "80%"; description = "Open the session shelf"; }

          # tools/herdr-run: a single fzf command palette over resume, live
          # agents (`herdr agent list`), and mirror actions (`herdr plugin
          # action list --plugin mirror`) — every action the alt+... chords
          # below also reach. alt is unreliable across terminals (see the
          # [keys] comment in `herdr --default-config`) and unusable at all on
          # some (Termux and other droid-profile terminals), so the palette
          # lives on a plain-letter prefix chord instead — f is otherwise
          # unbound. herdr-run itself is always reachable typed, with no
          # keybinding, on every profile.
          { key = "prefix+f"; type = "popup"; command = "herdr-run"; width = "90%"; height = "80%"; description = "Command palette"; }
          # Same palette, pre-filtered to mirror actions — m is otherwise
          # unbound too, and worth keeping as a direct shortcut alongside the
          # shift+m/s/b quick actions below.
          { key = "prefix+m"; type = "popup"; command = "herdr-run mirror"; width = "90%"; height = "80%"; description = "Mirror: run an action"; }

          # herdr-mirror plugin (github:nikok6/herdr-mirror, ~/.config/herdr-mirror/hosts.toml):
          # folds remote hosts' herdr sessions into this sidebar as <host>:<name>
          # mirror workspaces.
          { key = "prefix+shift+m"; type = "plugin_action"; command = "mirror.start"; description = "Mirror: start"; }
          { key = "prefix+shift+s"; type = "plugin_action"; command = "mirror.pause"; description = "Mirror: pause"; }
          { key = "prefix+shift+b"; type = "plugin_action"; command = "mirror.restore"; description = "Mirror: restore"; }
          { key = "prefix+alt+d"; type = "plugin_action"; command = "mirror.teardown"; description = "Mirror: tear down"; }
          { key = "prefix+alt+n"; type = "plugin_action"; command = "mirror.remote-new-workspace"; description = "Mirror: new remote workspace"; }
          { key = "prefix+alt+c"; type = "plugin_action"; command = "mirror.remote-new-tab"; description = "Mirror: new remote tab"; }
          { key = "prefix+alt+v"; type = "plugin_action"; command = "mirror.remote-split-right"; description = "Mirror: split remote right"; }
          { key = "prefix+alt+minus"; type = "plugin_action"; command = "mirror.remote-split-down"; description = "Mirror: split remote down"; }
          # Counterpart to the built-in prefix+shift+x (close tab).
          { key = "prefix+u"; type = "plugin_action"; command = "restore-tab.restore"; description = "Restore the closed tab"; }
          # Copy mode yanks, but herdr has no paste action to pair with it
          # (still true in 0.8.2), so prefix+] injects the text through the
          # socket API instead. See scripts/herdr-paste.py for why it goes
          # through pane.send_input rather than `herdr pane send-text`.
          #
          # prefix+y is the clipboard-free half: prefix+[ copy mode can only
          # yank into the system clipboard, so this opens the pane's history
          # in nvim and lets its registers hold the text. prefix+] prefers
          # what it wrote and falls back to the clipboard, which keeps the
          # native copy mode usable; prefix+shift+] forces the clipboard.
          #
          # On an agent pane that history is the agent's session log rather
          # than the scrollback, which alternate-screen renderers leave empty;
          # prefix+[ has no such escape hatch and stays blank there.

          # nvim's <A-j> (ToggleTerm) counterpart: prefix+backtick over a bare
          # alt+j, both because alt chords are unreliable on this profile's
          # terminals (see the prefix+f comment above) and because a raw
          # alt+j binding would shadow the very nvim mapping this mirrors
          # whenever nvim runs inside a pane. Backtick follows the toggle
          # terminal convention every other tool already uses (VS Code's
          # ctrl+backtick, i3's scratchpad, ...).
          {
            key = "prefix+backtick";
            type = "shell";
            description = "toggle terminal tab";
            command = "${config.home.homeDirectory}/dotfiles/scripts/herdr-toggle-terminal.sh";
          }
          {
            key = "prefix+y";
            type = "popup";
            description = "copy (nvim)";
            command = "${config.home.homeDirectory}/dotfiles/scripts/herdr-copy.sh";
            width = "90%";
            height = "90%";
          }
          {
            key = "prefix+]";
            type = "shell";
            description = "paste";
            command = "${config.home.homeDirectory}/dotfiles/scripts/herdr-paste.py";
          }
          {
            key = "prefix+shift+]";
            type = "shell";
            description = "paste clipboard";
            command = "${config.home.homeDirectory}/dotfiles/scripts/herdr-paste.py --source clipboard";
          }
        ];
      };

      experimental = {
        # Prefix chords are swallowed while a Japanese IME is composing.
        # macOS/Windows only; a no-op on the Linux profiles.
        switch_ascii_input_source_in_prefix = true;
      };
    };
  };

  # `plugin link` copies the manifest into ~/.config/herdr/plugins.json rather
  # than following it, and the store path moves on every rebuild, so this has
  # to run again on every switch. Linking an already-linked plugin replaces the
  # entry, which is exactly what that needs.
  home.activation.linkHerdrVibeResume = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
    export PATH="${pkgs.herdr}/bin:$PATH"
    herdr plugin link ${vibeResumePlugin} >/dev/null ||
      echo "herdr vibe-resume plugin link failed, continuing"
  '';

  home.activation.linkHerdrRestoreTab = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
    export PATH="${pkgs.herdr}/bin:$PATH"
    herdr plugin link ${restoreTabPlugin} >/dev/null ||
      echo "herdr restore-tab plugin link failed, continuing"
  '';

  home.activation.installHerdrConfig = mergedConfig.activation {
    format = "toml";
    target = "${config.xdg.configHome}/herdr/config.toml";
    generated = config.xdg.configFile."herdr/config.toml".source;
  };
}
