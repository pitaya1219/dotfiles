{ config, lib, pkgs, ... }:

let
  cfg = config.programs.degoog;

  packages = pkgs.callPackage ./degoog/package.nix { inherit (cfg) caCertFile engines; };

  dataDir = "${config.xdg.dataHome}/degoog";
  mcpDataDir = "${config.xdg.dataHome}/degoog-mcp";
  logDir = "${config.home.homeDirectory}/Library/Logs/degoog";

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

  confined = { name, root, entry, writable, port, reaches ? [ ], environment, secrets ? "" }: pkgs.writeShellApplication {
    inherit name;
    runtimeInputs = [ pkgs.coreutils ];
    text = ''
      umask 077
      mkdir -p ${lib.escapeShellArg writable}/tmp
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

  server = confined {
    name = "degoog";
    root = "${packages.degoog}/share/degoog";
    entry = "src/server/index.ts";
    writable = dataDir;
    inherit (cfg) port;
    # Left unset, degoog makes one up and prints it to the log.
    secrets = ''DEGOOG_SETTINGS_PASSWORDS="$(head -c 24 /dev/urandom | base64)"'';
    environment = {
      DEGOOG_BIND_ADDRESS = "127.0.0.1";
      DEGOOG_PORT = toString cfg.port;
      DEGOOG_DATA_DIR = dataDir;
      DEGOOG_ENGINES_DIR = "${packages.degoog}/share/degoog/engines";
      DEGOOG_OUTGOING_ALLOWED_HOSTS = lib.concatStringsSep "," cfg.engineHosts;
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

  agent = name: program: {
    enable = true;
    config = {
      Label = "org.degoog.${name}";
      ProgramArguments = [ (lib.getExe program) ];
      RunAtLoad = true;
      KeepAlive = true;
      ProcessType = "Background";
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
      default = [ "duckduckgo" "google-cse" ];
      description = "Directories of degoog-org/official-extensions to install. Each is on by default.";
    };

    engineHosts = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ "duckduckgo.com" "*.duckduckgo.com" "cse.google.com" ];
      description = ''
        The hosts the degoog process may fetch from through its own fetch. An
        engine calling the runtime's fetch directly is not held to this.
      '';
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
      degoog = agent "server" server;
      degoog-mcp = agent "mcp" mcp;
    };
  };
}
