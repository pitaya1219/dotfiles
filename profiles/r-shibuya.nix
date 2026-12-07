{ nixpkgs, home-manager, overlays, extraModules ? [], nix-darwin ? null }:

let
  lib = nixpkgs.lib;
  system = "aarch64-darwin";
  netskopeCA = "/Library/Application Support/Netskope/STAgent/data/nscacert_combined.pem";

  nixpkgsConfig = {
    allowUnfreePredicate = pkg: builtins.elem (lib.getName pkg) [
      "claude"
      "specs.nvim"
    ];
    packageOverrides = pkgs: {
      neovim-unwrapped = pkgs.neovim-unwrapped.overrideAttrs (_: {
        doCheck = false;
        doInstallCheck = false;
        checkPhase = "echo 'Tests skipped on macOS'";
      });
    };
  };

  darwinOverlays = [
    overlays.neovim-nightly
    overlays.mistral-vibe
    overlays.fix-neovim-lua-passthru
    overlays.logseq-view
    overlays.nix-claude-code
    overlays.herdr
    overlays.fix-passage-platform-path

    # Hydra does not cache opencode on aarch64-darwin (2.2.6 ended in "output
    # size limit exceeded"), so its node_modules is fetched here, and bun
    # rejects Netskope's re-signed certificates. It ignores NIX_SSL_CERT_FILE
    # but reads NODE_EXTRA_CA_CERTS; nix.conf has sandbox = false, so the build
    # can read the CA. It goes under env because the derivation sets
    # __structuredAttrs, which keeps top-level attributes out of the builder's
    # environment. Drop once Hydra serves opencode again.
    #
    # nixpkgs' darwin outputHash for 2.3.0 does not match what bun installs
    # (the same hash on every rebuild); master had moved to 2.4.1 with a new
    # hash. Keyed on the version so a nixpkgs update falls back to upstream's.
    (final: prev: {
      opencode = prev.opencode.overrideAttrs (old: {
        node_modules = old.node_modules.overrideAttrs (nmOld: {
          env = (nmOld.env or { }) // { NODE_EXTRA_CA_CERTS = netskopeCA; };
        } // prev.lib.optionalAttrs (old.version == "2.3.0") {
          outputHash = "sha256-CuiNzUinBZ4I9cFRynqvqZ0RLcRigWSd9HFviW+a+wU=";
        });
      });
    })
  ];

  # Shared home-manager modules used by both mkHomeConfiguration and mkDarwinConfiguration
  homeModules = extraModules ++ [
    ({ config, pkgs, lib, ... }: {
      dotfiles.protonPass.caCertFile = "/Library/Application Support/Netskope/STAgent/data/nscacert_combined.pem";

      dotfiles.claudeJson.claudeAiMcpEverConnected = [ "claude.ai Asana" "claude.ai GitHub Integration" "claude.ai Slack" ];

      dotfiles.claude-code.model = "opus";

      # This is the only profile signed in to the work Asana and Gitea, so it is
      # the only one that takes the skills excluded by default in agent.nix.
      dotfiles.agent.skills.exclude = [];

      dotfiles.agent.asana = {
        projectGid = "1208405292637994";
        todoSectionGid = "1209218441201478";
        token = { command = "passage show asana/pat"; };
      };

      # Replaces an always-open Asana browser tab, whose only job was
      # notifications, with a launchd one-shot that exits between polls.
      programs.asana-notify = {
        enable = true;
        agent.enable = true;
      };

      programs.mtg-minutes = {
        enable = true;
        settings = {
          nextcloud_url_cmd = "passage show logseq-assets/nextcloud/host";
          nextcloud_user_cmd = "passage show logseq-assets/nextcloud/ryu/id";
          nextcloud_password_cmd = "passage show logseq-assets/nextcloud/ryu/password";
        };

        # 右Command 単独押しで voice-in をトグルする Karabiner ルールを配置する
        # (置くだけでは効かない。Karabiner の GUI で一度だけ有効化する)。
        # 送出するのは常駐プロセスだけで、ホットキーが叩く --toggle は socket に
        # 書くクライアントなので、ホットキー側にアクセシビリティ許可は要らない。
        voiceIn.karabiner.enable = true;

        # daemon.enable は入れていない。launchd が上げた常駐は責任プロセスが
        # 自分自身になり、ターミナルに与えたアクセシビリティ許可が効かないため。
        # 常駐は端末から `voice-in --daemon` で上げる(iTerm の許可がそのまま効く)。
      };

      programs.browse.enable = true;

      # The meeting setup routes output through the 会議用 multi-output device,
      # which has no volume of its own, so the volume keys go through outvol.
      programs.outvol = {
        enable = true;
        karabiner.enable = true;
      };

      programs.degoog = {
        enable = true;
        caCertFile = netskopeCA;
      };

      # The llama-server on this machine is the only inference endpoint here —
      # this is a corporate laptop, so no prompt leaves it. It is started by
      # ./r-shibuya/local-llm.nix; pi and shellm below both talk to it. What
      # does leave is each search query pi writes and each page it reads.
      programs.pi = {
        enable = true;
        mcpServers.web = {
          url = config.programs.degoog.mcpUrl;
          timeout = 120;
          exposure = "hidden";
          toolExposure = {
            bundle_search = "direct";
            scrape = "direct";
          };
        };
        default = "local";
        local = {
          enable = true;
          model = "spark-x2.6-4b";
          # --ctx-size in ./r-shibuya/local-llm.nix.
          contextWindow = 65536;
          # Without thinking Spark often answers in prose instead of calling
          # the tool.
          defaultThinkingLevel = "low";
          extraProvider.compat.supportsReasoningEffort = true;
          extraModel = {
            reasoning = true;
            # Spark's chat template takes only these efforts and answers 400 to
            # any other; an unmapped `off` sends nothing, and Spark then reasons
            # at high.
            thinkingLevelMap = {
              off = "none";
              minimal = null;
              low = "low";
              medium = null;
              high = "high";
            };
            # Spark's recommended sampling.
            samplingParams = {
              temperature = 1.0;
              top_p = 0.95;
              top_k = 0;
            };
          };
        };
      };

      programs.shellm = {
        enable = true;
        local.model = "spark-x2.6-4b";
        reasoningEffort = "none";
        timeout = 30;
      };

      programs.obs-noise-cancel = {
        enable = true;
        configSourceDir = ./r-shibuya/obs;
      };

      dotfiles.agent.dailyReport = {
        sources = {
          github = { user = "pitaya1219"; };
          slack = { user_id = "U05BARN5R98"; user_name = "r-shibuya"; };
          asana = true;
          logseq = true;
          sessions = { dir = "~/agent-sessions"; };
        };
        output = { logseq = true; };
      };

      imports = [
        ../shared/activations/proton-pass.nix
        ../shared/activations/gapplin.nix
        ./r-shibuya/corp.nix
        ./r-shibuya/elec-team-activity-digest.nix
        ../shared/programs/bare.nix
        ../shared/programs/logseq-view.nix
        ./r-shibuya/logseq-desktop.nix
        ./r-shibuya/local-llm.nix
        ../shared/programs/mtg-minutes.nix
        ../shared/programs/browse.nix
        ../shared/programs/outvol.nix
        ../shared/programs/obs.nix
        ((import ../lib/taskfile-overrides.nix { inherit lib pkgs; }).forProfile "r-shibuya")
        ../shared/programs/bash.nix
        ../shared/programs/claude-code.nix
        ../shared/programs/opencode.nix
        ../shared/programs/vibe.nix
        ../shared/programs/shellm.nix
        ../shared/programs/pi.nix
        ../shared/programs/degoog.nix
        ../shared/programs/git.nix
        ../shared/programs/neovim.nix
        ../shared/programs/herdr.nix
        ../shared/programs/asana-notify.nix
        ../shared/programs/agent-open.nix
        ../shared/programs/herdr-run.nix
        ../shared/programs/starship.nix
        ../shared/programs/readline.nix
        ./r-shibuya/ssh/config.nix
        ((import ../lib/bash-extension.nix { inherit lib; }).forProfile "r-shibuya")
        ((import ../lib/neovim-overrides.nix { inherit lib; }).forProfile "r-shibuya")
        ((import ../lib/starship-extension.nix { inherit lib pkgs; }).forProfile "r-shibuya")
      ];

      home = {
        username = "r-shibuya";
        homeDirectory = "/Users/r-shibuya";
        stateVersion = "23.11";
        packages = with pkgs; [
          cloudflared
          docker
          docker-credential-helpers
          beamPackages.elixir
          elixir-ls
          gitea-mcp-server
          mistral-vibe
          rclone
          tailscale
          xlsx2csv
          colordiff
          coreutils
          gh
          ghostscript
          go-task
          joplin
          nmap
          parallel
          parquet-tools
          potrace
          pstree
          scrcpy
          watch
          wireguard-tools
        ];
      };
    })
  ];
in
{
  mkHomeConfiguration = home-manager.lib.homeManagerConfiguration {
    pkgs = import nixpkgs {
      inherit system;
      overlays = darwinOverlays;
    };
    modules = homeModules ++ [
      { nixpkgs.config = nixpkgsConfig; }
    ];
  };

  mkDarwinConfiguration = if nix-darwin == null then null else nix-darwin.lib.darwinSystem {
    inherit system;
    specialArgs = { inherit nixpkgsConfig netskopeCA; };
    modules = [
      home-manager.darwinModules.home-manager
      ({ pkgs, lib, ... }: {
        nixpkgs.overlays = darwinOverlays;

        home-manager = {
          useGlobalPkgs = true;
          useUserPackages = true;
          users.r-shibuya.imports = homeModules;
        };
      })
      ./r-shibuya/darwin.nix
      ./r-shibuya/nix-cache.nix
    ];
  };
}
