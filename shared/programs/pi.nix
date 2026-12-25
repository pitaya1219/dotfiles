{ config, lib, pkgs, ... }:

let
  cfg = config.programs.pi;
  mergedConfig = import ../../lib/merged-config.nix { inherit config lib pkgs; };
  agentDir = "${config.home.homeDirectory}/.pi/agent";
  json = name: value: pkgs.writeText name (builtins.toJSON value);

  pitayaEnv = ''
    PI_PITAYA_CLIENT_ID="${cfg.pitaya.clientId}"
    PI_PITAYA_TOKEN_URL="${cfg.pitaya.tokenUrl}"
    PI_PITAYA_DEVICE_URL="${cfg.pitaya.deviceUrl}"
    export PI_PITAYA_CLIENT_ID PI_PITAYA_TOKEN_URL PI_PITAYA_DEVICE_URL
  '';

  pitayaToken = pkgs.writeShellApplication {
    name = "pi-pitaya-token";
    runtimeInputs = with pkgs; [ curl jq coreutils util-linux ];
    text = pitayaEnv + builtins.readFile ../../tools/pi/pitaya-token.sh;
    meta = {
      description = "Print a cached bearer token for the homelab inference endpoint";
      mainProgram = "pi-pitaya-token";
    };
  };

  pitayaLogin = pkgs.writeShellApplication {
    name = "pi-pitaya-login";
    runtimeInputs = with pkgs; [ curl jq coreutils ];
    text = pitayaEnv + builtins.readFile ../../tools/pi/pitaya-login.sh;
    meta = {
      description = "Sign in to the homelab inference endpoint for pi-pitaya-token";
      mainProgram = "pi-pitaya-login";
    };
  };

  free = { input = 0; output = 0; cacheRead = 0; cacheWrite = 0; };

  providers =
    lib.optionalAttrs cfg.local.enable {
      local = lib.recursiveUpdate {
        name = "Local";
        inherit (cfg.local) baseUrl;
        api = "openai-completions";
        # No local server here checks a key, but pi lists a model only once it
        # can resolve one.
        apiKey = "no-auth-required";
        models = [ (lib.recursiveUpdate {
          id = cfg.local.model;
          inherit (cfg.local) contextWindow;
          cost = free;
        } cfg.local.extraModel) ];
      } cfg.local.extraProvider;
    }
    # An extension registers pitaya with every model llm-proxy lists
    # (tools/pi/pitaya-models.ts). This entry only repeats its baseUrl: pi
    # rejects an empty provider entry, which is what the merge would otherwise
    # leave of the one models.json carried before the extension.
    // lib.optionalAttrs cfg.pitaya.enable {
      pitaya = { inherit (cfg.pitaya) baseUrl; };
    };

  pitayaExtension = pkgs.writeText "pitaya.ts" (builtins.replaceStrings [ "@PITAYA@" ] [
    (builtins.toJSON {
      inherit (cfg.pitaya) baseUrl;
      tokenCommand = lib.getExe pitayaToken;
      defaultModel = cfg.pitaya.model;
      defaultContext = cfg.pitaya.contextWindow;
    })
  ] (builtins.readFile ../../tools/pi/pitaya-models.ts));

  defaultModels =
    lib.optionalAttrs cfg.local.enable { local = cfg.local.model; }
    // lib.optionalAttrs cfg.pitaya.enable { pitaya = cfg.pitaya.model; };
  defaultModel = defaultModels.${cfg.default} or null;
in
{
  options.programs.pi = {
    enable = lib.mkEnableOption ''
      the pi coding agent, wired to the endpoints below.

      models.json, mcp.json and settings.json are merged into rather than
      linked, so what pi writes there itself (/model, /mcp, /settings)
      survives a switch
    '';

    default = lib.mkOption {
      type = lib.types.enum [ "local" "pitaya" ];
      description = ''
        The provider pi starts on. The other stays reachable with `/model`.
      '';
    };

    local = {
      enable = lib.mkEnableOption "an OpenAI-compatible server reachable without auth as a provider";

      baseUrl = lib.mkOption {
        type = lib.types.str;
        default = "http://127.0.0.1:11434/v1";
      };

      model = lib.mkOption {
        type = lib.types.str;
        example = "gemma-4-e2b";
        description = "The model id the server reports on /v1/models.";
      };

      contextWindow = lib.mkOption {
        type = lib.types.ints.positive;
        description = ''
          The context the server was started with. pi compacts against this,
          and the server does not report it.
        '';
      };

      defaultThinkingLevel = lib.mkOption {
        type = lib.types.enum [ "off" "minimal" "low" "medium" "high" "xhigh" "max" ];
        default = "off";
        description = ''
          The level pi starts on when `extraModel.reasoning` is set; shift+tab
          changes it per session. Off by default because a small local model
          can spend a minute a turn thinking.
        '';
      };

      extraProvider = lib.mkOption {
        type = lib.types.attrs;
        default = { };
        description = ''
          Merged over the provider entry in models.json, for the `compat`
          fields pi cannot auto-detect from a localhost URL.
        '';
      };

      extraModel = lib.mkOption {
        type = lib.types.attrs;
        default = { };
        description = ''
          Merged over the model entry in models.json: `reasoning`,
          `thinkingLevelMap`, `samplingParams` and the like.
        '';
      };
    };

    mcpServers = lib.mkOption {
      type = lib.types.attrsOf lib.types.attrs;
      default = { };
      description = "Entries for `mcpServers` in pi's mcp.json.";
    };

    pitaya = {
      enable = lib.mkEnableOption "koi's endpoint at ai.pitaya.f5.si as a provider";

      baseUrl = lib.mkOption {
        type = lib.types.str;
        default = "https://ai.pitaya.f5.si/v1";
      };

      model = lib.mkOption {
        type = lib.types.str;
        default = "Gemma-4";
        description = ''
          The model pi starts on. Every model llm-proxy lists on /v1/models
          is selectable with /model; this one is also there before the first
          list has been fetched.
        '';
      };

      contextWindow = lib.mkOption {
        type = lib.types.ints.positive;
        default = 65536;
        description = "Context window for a model whose listing carries none.";
      };

      tokenUrl = lib.mkOption {
        type = lib.types.str;
        default = "https://auth.pitaya.f5.si/oauth/v2/token";
      };

      deviceUrl = lib.mkOption {
        type = lib.types.str;
        default = "https://auth.pitaya.f5.si/oauth/v2/device_authorization";
      };

      clientId = lib.mkOption {
        type = lib.types.str;
        default = "403613013577367554";
        description = ''
          The client id of homelab's `ai-cli` Zitadel application
          (core/identity/tofu/ai.tf). A public client: no secret exists,
          the token is the signed-in person's, and `pi-pitaya-login`
          signs in.
        '';
      };
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = defaultModel != null;
        message = ''programs.pi.default is "${cfg.default}", which is not an enabled provider.'';
      }
    ];

    # pi-pitaya-token is on PATH for other clients too (homelab's eval suite).
    home.packages = [ pkgs.pi-coding-agent ] ++ lib.optionals cfg.pitaya.enable [ pitayaToken pitayaLogin ];

    home.file.".pi/agent/AGENTS.md".source = ./agent/conventions.md;
    home.file.".pi/agent/prompts/git-commit.md".source = ./agent/commands/git/commit.md;
    home.file.".pi/agent/prompts/git-create-pr.md".source = ./agent/commands/git/create-pr.md;
    home.file.".pi/agent/extensions/dotfiles.ts".source = ../../tools/pi/dotfiles.ts;

    # Reports pi's state and session to herdr. herdr writes the extension
    # itself, so it stays in step with the herdr on PATH.
    home.activation.installHerdrPi = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
      run mkdir -p "${agentDir}"
      run --silence ${pkgs.herdr}/bin/herdr integration install pi ||
        echo "herdr pi integration install failed, continuing"
    '';

    home.file.".pi/agent/extensions/pitaya.ts" = lib.mkIf cfg.pitaya.enable { source = pitayaExtension; };

    home.activation.installPiModels = mergedConfig.activation {
      format = "json";
      target = "${agentDir}/models.json";
      generated = "${json "pi-models.json" { inherit providers; }}";
    };

    home.activation.installPiMcp = mergedConfig.activation {
      format = "json";
      target = "${agentDir}/mcp.json";
      generated = "${json "pi-mcp.json" { inherit (cfg) mcpServers; }}";
    };

    home.activation.installPiSettings = mergedConfig.activation {
      format = "json";
      target = "${agentDir}/settings.json";
      generated = "${json "pi-settings.json" ({
        defaultProvider = cfg.default;
        defaultModel = if defaultModel == null then "" else defaultModel;
      } // lib.optionalAttrs (cfg.default == "local" && cfg.local.extraModel.reasoning or false) {
        inherit (cfg.local) defaultThinkingLevel;
      })}";
    };
  };
}
