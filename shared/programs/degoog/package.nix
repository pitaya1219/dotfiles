{ lib, stdenvNoCC, fetchFromGitHub, bun, caCertFile ? null, engines }:

let
  extensions = fetchFromGitHub {
    owner = "degoog-org";
    repo = "official-extensions";
    rev = "a429a95f3eeda0b40d640fe07fc7796f8ceec9ff";
    hash = "sha256-X8qsPdX+UqY6POoYQPNbZulvGDyIrEVFb752eJ8NMAs=";
  };

  nodeModules = { pname, version, src, hash }: stdenvNoCC.mkDerivation {
    pname = "${pname}-node-modules";
    inherit version src;
    nativeBuildInputs = [ bun ];
    # bun ignores NIX_SSL_CERT_FILE.
    env = lib.optionalAttrs (caCertFile != null) { NODE_EXTRA_CA_CERTS = caCertFile; };
    dontConfigure = true;
    buildPhase = ''
      runHook preBuild
      export HOME=$TMPDIR
      bun install --frozen-lockfile --ignore-scripts --no-progress --backend=copyfile
      runHook postBuild
    '';
    installPhase = ''
      runHook preInstall
      rm -rf node_modules/.cache
      cp -R node_modules $out
      runHook postInstall
    '';
    dontFixup = true;
    outputHashMode = "recursive";
    outputHashAlgo = "sha256";
    outputHash = hash;
  };
in
{
  degoog = stdenvNoCC.mkDerivation (final: {
    pname = "degoog";
    version = "1.2.0";

    src = fetchFromGitHub {
      owner = "degoog-org";
      repo = "degoog";
      rev = "1f7d2f172aad3ed5e5a69aa227b384573203742c";
      hash = "sha256-bO0JoA5/gw43Y6B1CwZaFo8IJlwyn9yVgTktlDnjpF8=";
    };

    nativeBuildInputs = [ bun ];
    dontConfigure = true;

    buildPhase = ''
      runHook preBuild
      export HOME=$TMPDIR
      cp -R ${nodeModules {
        inherit (final) pname version src;
        hash = "sha256-oH71n4DB1bOQiJq9lU/A73CJ/BETdXfPCHHHhoPo+ys=";
      }} node_modules
      chmod -R u+w node_modules
      bun run build.ts
      runHook postBuild
    '';

    # The engines sit inside the tree because they import cheerio from it.
    installPhase = ''
      runHook preInstall
      mkdir -p $out/share/degoog
      cp -R package.json bunfig.toml tsconfig.json src node_modules $out/share/degoog/
      mkdir $out/share/degoog/engines
      for engine in ${lib.escapeShellArgs engines}; do
        cp -R ${extensions}/engines/$engine $out/share/degoog/engines/
      done
      mkdir -p $out/share/degoog/transports/brave-cdp
      cp ${./brave-cdp/index.js} $out/share/degoog/transports/brave-cdp/index.js
      runHook postInstall
    '';

    dontFixup = true;
    meta.license = lib.licenses.agpl3Plus;
  });

  degoog-mcp = stdenvNoCC.mkDerivation (final: {
    pname = "degoog-mcp";
    version = "0.4.1";

    src = fetchFromGitHub {
      owner = "degoog-org";
      repo = "mcp";
      rev = "160ec0c4756f54f18e8b2421645919e2662fda28";
      hash = "sha256-bFKFOn9xYL+qpff9/Bj7ADwwpnb9LTNTZhBNoxJjD38=";
    };

    dontBuild = true;

    installPhase = ''
      runHook preInstall
      mkdir -p $out/share/degoog-mcp
      cp -R package.json bunfig.toml tsconfig.json src $out/share/degoog-mcp/
      cp -R ${nodeModules {
        inherit (final) pname version src;
        hash = "sha256-zf4m4iXLxijVkVOZ2rZ7a/qyYkXD+jp1hBjEuM3SY6c=";
      }} $out/share/degoog-mcp/node_modules
      runHook postInstall
    '';

    dontFixup = true;
    meta.license = lib.licenses.agpl3Plus;
  });
}
