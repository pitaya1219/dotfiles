{ config, lib, pkgs, ... }:

let
  cfg = config.programs.searxng;

  settings = pkgs.writeText "searxng-settings.yml" (builtins.toJSON {
    use_default_settings.engines.keep_only = cfg.engines;
    # Some engines ship disabled or inactive, and keep_only leaves them so.
    engines = map (name: { inherit name; inactive = false; disabled = false; }) cfg.engines;
    general.enable_metrics = false;
    search = {
      # JSON is off by default and is what mcp-searxng asks for.
      formats = [ "html" "json" ];
      autocomplete = "";
    };
    server = {
      bind_address = "127.0.0.1";
      inherit (cfg) port;
      limiter = false;
      image_proxy = false;
    };
  });

  searxng = pkgs.writeShellApplication {
    name = "searxng-local";
    runtimeInputs = [ pkgs.searxng pkgs.openssl ];
    text = ''
      SEARXNG_SETTINGS_PATH=${settings}
      SEARXNG_SECRET=$(openssl rand -hex 32)
      export SEARXNG_SETTINGS_PATH SEARXNG_SECRET
    '' + lib.optionalString (cfg.caCertFile != null) ''
      SSL_CERT_FILE=${lib.escapeShellArg cfg.caCertFile}
      REQUESTS_CA_BUNDLE=$SSL_CERT_FILE
      export SSL_CERT_FILE REQUESTS_CA_BUNDLE
    '' + ''
      exec searxng-run
    '';
  };

  logFile = "${config.home.homeDirectory}/Library/Logs/searxng.log";
in
{
  options.programs.searxng = {
    enable = lib.mkEnableOption ''
      a SearXNG on loopback, started at login.

      No search provider sits in between, but the query itself still goes from
      this machine to the engines in `engines`
    '';

    port = lib.mkOption {
      type = lib.types.port;
      default = 18888;
    };

    url = lib.mkOption {
      type = lib.types.str;
      readOnly = true;
      default = "http://127.0.0.1:${toString cfg.port}";
    };

    engines = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      # Not brave: it cloaks result URLs, which come back with no host
      # (searxng/searxng#6967).
      default = [
        "duckduckgo"
        "google cse"
        "mojeek"
        # In SearXNG's `it` category, so only a query with a bang (`!it`,
        # `!mdn`) reaches these. In `general` they bury the web results: mdn
        # and microsoft learn answer any query at all.
        "github"
        "stackoverflow"
        "mdn"
        "microsoft learn"
        "npm"
      ];
      description = "The engines queries may be sent to, by SearXNG's names.";
    };

    caCertFile = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "CA bundle to trust, where a proxy re-signs TLS.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [{
      assertion = pkgs.stdenv.hostPlatform.isDarwin;
      message = "programs.searxng only has a launchd agent.";
    }];

    launchd.agents.searxng = {
      enable = true;
      config = {
        Label = "org.searxng.local";
        ProgramArguments = [ (lib.getExe searxng) ];
        RunAtLoad = true;
        KeepAlive = true;
        ProcessType = "Background";
        StandardOutPath = logFile;
        StandardErrorPath = logFile;
      };
    };
  };
}
