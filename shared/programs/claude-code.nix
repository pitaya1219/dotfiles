{ config, pkgs, lib, ... }:

{
  imports = [ ./agent.nix ./mcp-servers.nix ];

  options = {
    dotfiles.claudeJson = lib.mkOption {
      type = lib.types.attrsOf lib.types.anything;
      default = {};
    };

    dotfiles.claude-code.mcpServers = lib.mkOption {
      type = lib.types.attrsOf lib.types.anything;
      default = {};
    };

    dotfiles.claude-code.model = lib.mkOption {
      type = lib.types.str;
      default = "sonnet";
    };

    # Values for the extraKnownMarketplaces key of ~/.claude/settings.json:
    # marketplace name -> { source = ...; }. Both this and enabledPlugins have
    # scope "Any file" in Claude Code's settings, so the user-level settings
    # file is enough. Claude Code itself clones a github marketplace into
    # ~/.claude/plugins/marketplaces/ and installs enabled plugins into
    # ~/.claude/plugins/cache/ on first start, so the first launch after a
    # switch needs network; Nix only writes the two keys below.
    dotfiles.claude-code.pluginMarketplaces = lib.mkOption {
      type = lib.types.attrsOf lib.types.anything;
      default = {
        loom = {
          source = {
            source = "github";
            repo = "loom-fun/loom-skills";
          };
        };
      };
    };

    # Values for the enabledPlugins key of ~/.claude/settings.json:
    # plugin-name@marketplace-name -> boolean.
    dotfiles.claude-code.enabledPlugins = lib.mkOption {
      type = lib.types.attrsOf lib.types.bool;
      default = {
        "loom@loom" = true;
      };
    };
  };

  config = let
    mergedConfig = import ../../lib/merged-config.nix { inherit config lib pkgs; };
    nixClaudeJson = pkgs.writeText "claude-json-nix" (builtins.toJSON config.dotfiles.claudeJson);
  in {
    # bubblewrap is Claude Code's OS-level sandbox backend on Linux
    # (`sandbox.enabled` in settings.json); without it on PATH the feature
    # fails or silently falls back depending on `sandbox.failIfUnavailable`.
    # macOS has no bubblewrap -- the package is Linux-only in nixpkgs, so
    # naming it unconditionally breaks evaluation there -- and needs none:
    # the sandbox runs on seatbelt, which ships with the system.
    home.packages = lib.optional pkgs.stdenv.hostPlatform.isLinux pkgs.bubblewrap;

    # Remote HTTP MCP servers from the shared dotfiles.httpMcpServers option.
    # The url (e.g. Windmill's issued MCP URL) already carries its own auth
    # token as a query param; Claude Code expands the ${VAR} placeholder from
    # its own process env at connect time, so the token is never written here.
    dotfiles.claude-code.mcpServers = (lib.mapAttrs (_: srv: {
      type = "http";
      url = srv.url;
    }) (lib.filterAttrs (_: srv: lib.elem "claude" srv.clients) config.dotfiles.httpMcpServers)) // {
      gitea = {
        command = "gitea-mcp";
        args = [
          "-host"
          "\${GITEA_HOST}"
          "-token"
          "\${GITEA_CLAUDE_BOT_TOKEN}"
          "-tools"
          "\${GITEA_TOOLS}"
        ];
        env = {
          GITEA_USER = "claude-bot";
        };
      };
    };

    dotfiles.claudeJson.mcpServers = config.dotfiles.claude-code.mcpServers;

    # User-level memory. Claude Code expands @-imports in CLAUDE.md, so this
    # stays a stub that pulls in the shared conventions; Claude-specific rules
    # can be appended below the import without forking the shared file.
    home.file.".claude/CLAUDE.md".text = ''
      @${config.home.homeDirectory}/.agent/conventions.md
    '';

    home.file.".claude/commands".source = config.lib.file.mkOutOfStoreSymlink "${config.home.homeDirectory}/.agent/commands";
    home.file.".claude/skills".source = config.lib.file.mkOutOfStoreSymlink "${config.home.homeDirectory}/.agent/skills";

    # Claude Code-specific subagents (not shared via ~/.agent — Vibe's agents
    # live in ~/.vibe/agents as TOML, incompatible with these markdown definitions).
    # explore.md overrides the built-in Explore agent to pin it to Haiku:
    # since v2.1.198 the built-in inherits the main session model, so
    # exploration on an Opus/Sonnet session burns expensive tokens.
    home.file.".claude/agents" = {
      source = ./claude-code/agents;
      recursive = true;
    };

    # secret_guard.py imports the shared scanner from ~/.agent/secret_guard
    # (see agent.nix) via a relative sys.path insert, mirroring the
    # session_boundary hook pattern.
    home.file.".claude/hooks" = {
      source = ./claude-code/hooks;
      recursive = true;
    };

    # Merged in rather than linked: Claude Code writes back into settings.json
    # (`/config`, "always allow"), which a store symlink refuses.
    home.file.".claude/settings.json".enable = lib.mkForce false;
    home.activation.claudeSettings = mergedConfig.activation {
      format = "json";
      target = "${config.home.homeDirectory}/.claude/settings.json";
      generated = config.home.file.".claude/settings.json".source;
      threeWay = false;
    };

    home.file.".claude/settings.json".text = builtins.toJSON ({
      statusLine = {
        type = "command";
        command = "${config.home.homeDirectory}/dotfiles/scripts/claude-statusline.sh";
      };
      model = config.dotfiles.claude-code.model;
      # OS-level (bubblewrap) isolation for Bash, on top of the PreToolUse
      # hooks each repo already carries. Left at the default
      # allowUnsandboxedCommands=true, so a sandbox violation surfaces as an
      # "unsandboxed retry?" prompt rather than a hard failure — tighten to
      # false later if prompts turn out to be too easy to rubber-stamp.
      sandbox.enabled = true;
      # Pinned rather than left to Claude Code, which otherwise decides through
      # a server-side gate and, after showing its upsell five times, persists
      # the answer by writing to this file — a read-only symlink into the Nix
      # store. Naming the renderer here settles it before the gate is consulted.
      #
      # "fullscreen" costs the host terminal its scrollback: the alternate
      # screen keeps every line inside the process, so herdr has nothing to
      # scroll, copy or read back. scripts/agent-transcript.py covers that by
      # reading the session log instead — see scripts/herdr-copy.sh.
      tui = "fullscreen";
      # Dedicated, passphrase-less herdr-mirror keys (see profiles/*/ssh/)
      # let an agent session ssh to dragonfruit/rose/aviateur with no human
      # in the loop. This is a hard deny, not "ask" — an agent can't
      # negotiate its way past it mid-session.
      permissions.deny = [ "Bash(ssh:*)" ];
      # ~/.agent/conventions.md asks every session to rename its own tab, and
      # the rename touches nothing but the label herdr draws. Confirming that
      # once per session would cost more attention than it protects.
      permissions.allow = [ "Bash(herdr-tab-name:*)" ];
      hooks = {
        PreToolUse = [
          {
            matcher = "Bash";
            hooks = [
              {
                type = "command";
                command = "python3 ${config.home.homeDirectory}/.claude/hooks/secret_guard.py";
              }
            ];
          }
        ];
        PostToolUse = [
          {
            matcher = "Bash|Read|Grep";
            hooks = [
              {
                type = "command";
                command = "python3 ${config.home.homeDirectory}/.claude/hooks/secret_guard.py";
              }
            ];
          }
        ];
        SessionStart = [
          {
            hooks = [
              {
                type = "command";
                command = "${config.home.homeDirectory}/dotfiles/scripts/herdr-agent-report.py --agent claude || true";
              }
            ];
          }
        ];
        Stop = [
          {
            matcher = "";
            hooks = [
              {
                type = "command";
                command = "${config.home.homeDirectory}/dotfiles/scripts/claude-notify.sh || true";
              }
              {
                type = "command";
                command = "agent-open --shelf-refresh || true";
              }
            ];
          }
        ];
        PermissionRequest = [
          {
            matcher = "";
            hooks = [
              {
                type = "command";
                command = "${config.home.homeDirectory}/dotfiles/scripts/claude-event-notify.sh || true";
              }
            ];
          }
        ];
        Notification = [
          {
            matcher = "";
            hooks = [
              {
                type = "command";
                command = "${config.home.homeDirectory}/dotfiles/scripts/claude-event-notify.sh || true";
              }
            ];
          }
        ];
      };
    } // lib.optionalAttrs (config.dotfiles.claude-code.pluginMarketplaces != {}) {
      extraKnownMarketplaces = config.dotfiles.claude-code.pluginMarketplaces;
    } // lib.optionalAttrs (config.dotfiles.claude-code.enabledPlugins != {}) {
      enabledPlugins = config.dotfiles.claude-code.enabledPlugins;
    });

    # Symlink to the Nix store — inspect this file to see what Nix contributes.
    home.file.".claude.json.nix".source = nixClaudeJson;

    # Merged into ~/.claude.json on every home-manager switch. References the
    # Nix store path directly so it is available before home.file links are created.
    home.activation.claudeJson = mergedConfig.activation {
      format = "json";
      target = "${config.home.homeDirectory}/.claude.json";
      generated = nixClaudeJson;
      threeWay = false;
    };
  };
}