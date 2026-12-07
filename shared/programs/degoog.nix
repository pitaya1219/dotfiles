{ config, lib, pkgs, ... }:

let
  cfg = config.programs.degoog;

  packages = pkgs.callPackage ./degoog/package.nix { inherit (cfg) caCertFile engines; };

  dataDir = "${config.xdg.dataHome}/degoog";
  mcpDataDir = "${config.xdg.dataHome}/degoog-mcp";
  logDir = "${config.home.homeDirectory}/Library/Logs/degoog";
  browserProfile = "${config.xdg.dataHome}/degoog-browser";

  # Engines are unsandboxed JavaScript, so the process is confined instead. It
  # keeps its own data directory and HTTPS, and loses the rest of the home
  # directory, other programs, and every other port. Hosts cannot be told apart
  # here, only ports.
  profile = { name, writable, port, reaches ? [ ] }: pkgs.writeText "${name}.sb" ''
    (version 1)
    (allow default)

    (deny file-write*)
    (allow file-write*
      (subpath "${writable}")
      (literal "/dev/null")
      (literal "/dev/dtracehelper"))

    (deny file-read-data
      (subpath "/Users")
      (subpath "/Volumes")
      (subpath "/private/tmp")
      (subpath "/private/var/folders"))
    (allow file-read-data (subpath "${writable}"))

    (deny process-exec*)
    (allow process-exec* (subpath "${pkgs.bun}"))

    (deny mach-lookup)
    (deny appleevent-send)

    (deny network*)
    (allow network-bind network-inbound (local ip "localhost:${toString port}"))
    (allow network-outbound
      (literal "/private/var/run/mDNSResponder")
      (remote tcp "*:443")
      ${lib.concatMapStringsSep "\n  " (p: ''(remote tcp "localhost:${toString p}")'') reaches})
  '';

  confined = { name, root, entry, writable, port, reaches ? [ ], environment, secrets ? "", prelude ? "" }: pkgs.writeShellApplication {
    inherit name;
    runtimeInputs = [ pkgs.coreutils pkgs.jq ];
    text = ''
      umask 077
      mkdir -p ${lib.escapeShellArg writable}/tmp
      ${prelude}
      cd ${root}
      exec /usr/bin/env -i \
        PATH=${pkgs.bun}/bin \
        HOME=${lib.escapeShellArg writable} \
        TMPDIR=${lib.escapeShellArg writable}/tmp \
        BUN_RUNTIME_TRANSPILER_CACHE_PATH=0 \
        ${secrets} \
        ${lib.concatStringsSep " \\\n  " (lib.mapAttrsToList (k: v: "${k}=${lib.escapeShellArg v}") environment)} \
        /usr/bin/sandbox-exec -f ${profile { inherit name writable port reaches; }} \
        ${pkgs.bun}/bin/bun run ${entry}
    '';
  };

  tls = lib.optionalAttrs (cfg.caCertFile != null) {
    NODE_EXTRA_CA_CERTS = cfg.caCertFile;
    SSL_CERT_FILE = cfg.caCertFile;
  };

  # degoog also writes this file, so the transport choice is merged into it
  # rather than replacing it.
  pluginSettings = pkgs.writeText "degoog-plugin-settings.json" (builtins.toJSON (lib.genAttrs
    (map (engine: "${engine}-engine") cfg.browser.engines)
    (_: { outgoingTransport = "brave-cdp-transport"; })));

  server = confined {
    name = "degoog";
    root = "${packages.degoog}/share/degoog";
    entry = "src/server/index.ts";
    writable = dataDir;
    inherit (cfg) port;
    reaches = lib.optional cfg.browser.enable cfg.browser.port;
    prelude = lib.optionalString cfg.browser.enable ''
      settings=${lib.escapeShellArg dataDir}/plugin-settings.json
      [ -s "$settings" ] || echo '{}' > "$settings"
      jq -s '.[0] * .[1]' "$settings" ${pluginSettings} > "$settings.new"
      mv "$settings.new" "$settings"
    '';
    # Left unset, degoog makes one up and prints it to the log.
    secrets = ''DEGOOG_SETTINGS_PASSWORDS="$(head -c 24 /dev/urandom | base64)"'';
    environment = {
      DEGOOG_BIND_ADDRESS = "127.0.0.1";
      DEGOOG_PORT = toString cfg.port;
      DEGOOG_DATA_DIR = dataDir;
      DEGOOG_ENGINES_DIR = "${packages.degoog}/share/degoog/engines";
      DEGOOG_TRANSPORTS_DIR = "${packages.degoog}/share/degoog/transports";
      DEGOOG_OUTGOING_ALLOWED_HOSTS = lib.concatStringsSep "," cfg.engineHosts;
      DEGOOG_BROWSER_ENDPOINT = "http://127.0.0.1:${toString cfg.browser.port}";
    } // tls;
  };

  mcp = confined {
    name = "degoog-mcp";
    root = "${packages.degoog-mcp}/share/degoog-mcp";
    entry = "src/main.ts";
    writable = mcpDataDir;
    port = cfg.mcpPort;
    reaches = [ cfg.port ];
    environment = {
      DEGOOG_MCP_BIND_HOST = "127.0.0.1";
      DEGOOG_MCP_PORT = toString cfg.mcpPort;
      DEGOOG_MCP_CONFIG = "${pkgs.writeText "degoog-mcp.yml" (builtins.toJSON {
        server = { host = "127.0.0.1"; port = cfg.mcpPort; };
        degoog.url = "http://127.0.0.1:${toString cfg.port}";
        # A small model answers from visible text and skips structuredContent.
        scrape.textMode = "full";
        bundleSearch.textMode = "full";
      })}";
    } // tls;
  };

  # Outside the sandbox: it starts the browser, which degoog may not.
  gate = pkgs.writeShellApplication {
    name = "degoog-browser-gate";
    text = ''
      mkdir -p ${lib.escapeShellArg browserProfile}
      export GATE_PORT=${toString cfg.browser.port}
      export GATE_BROWSER_PORT=${toString cfg.browser.devtoolsPort}
      export GATE_IDLE_SECONDS=${toString cfg.browser.idleSeconds}
      export GATE_BROWSER=${lib.escapeShellArg cfg.browser.executable}
      export GATE_PROFILE=${lib.escapeShellArg browserProfile}
      exec ${lib.getExe pkgs.bun} run ${./degoog/browser-gate.js}
    '';
  };

  agent = name: program: processType: {
    enable = true;
    config = {
      Label = "org.degoog.${name}";
      ProgramArguments = [ (lib.getExe program) ];
      RunAtLoad = true;
      KeepAlive = true;
      ProcessType = processType;
      StandardOutPath = "${logDir}/${name}.log";
      StandardErrorPath = "${logDir}/${name}.log";
    };
  };
in
{
  options.programs.degoog = {
    enable = lib.mkEnableOption ''
      degoog and its MCP server on loopback, started at login and confined with
      sandbox-exec.

      Queries go from this machine to the engines in `engines`, and bundle
      searches fetch the pages they find
    '';

    port = lib.mkOption {
      type = lib.types.port;
      default = 4444;
    };

    mcpPort = lib.mkOption {
      type = lib.types.port;
      default = 4443;
    };

    mcpUrl = lib.mkOption {
      type = lib.types.str;
      readOnly = true;
      default = "http://127.0.0.1:${toString cfg.mcpPort}/mcp";
    };

    engines = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ "duckduckgo" "startpage" ];
      description = "Directories of degoog-org/official-extensions to install. Each is on by default.";
    };

    engineHosts = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ "duckduckgo.com" "*.duckduckgo.com" "www.startpage.com" ];
      description = ''
        The hosts the degoog process may fetch from through its own fetch. An
        engine calling the runtime's fetch directly is not held to this. The
        check runs before the browser transport, so it holds there too.
      '';
    };

    browser = {
      enable = lib.mkEnableOption ''
        loading engine pages in a separate, minimized browser driven over
        DevTools. The browser starts on the first search and closes after
        `idleSeconds` without traffic. It uses its own profile under
        ~/.local/share/degoog-browser and is not confined
      '' // { default = true; };

      executable = lib.mkOption {
        type = lib.types.str;
        default = "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser";
        description = "A Chromium browser. It must run with a window: engines turn headless ones away.";
      };

      engines = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = cfg.engines;
        defaultText = lib.literalExpression "config.programs.degoog.engines";
        description = "Engines whose requests go through the browser.";
      };

      port = lib.mkOption {
        type = lib.types.port;
        default = 9333;
        description = "Where degoog reaches the browser; the gate that starts it listens here.";
      };

      devtoolsPort = lib.mkOption {
        type = lib.types.port;
        default = 9334;
      };

      idleSeconds = lib.mkOption {
        type = lib.types.ints.positive;
        default = 600;
      };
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
      message = "programs.degoog only has launchd agents, confined with macOS's sandbox-exec.";
    }];

    home.activation.createDegoogLogDir = lib.hm.dag.entryBefore [ "setupLaunchAgents" ] ''
      run install -d -m 700 ${lib.escapeShellArg logDir}
    '';

    launchd.agents = {
      degoog = agent "server" server "Background";
      degoog-mcp = agent "mcp" mcp "Background";
      degoog-browser = lib.mkIf cfg.browser.enable (agent "browser" gate "Standard");
    };
  };
}
