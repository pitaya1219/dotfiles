{ config, pkgs, lib, ... }:

let
  cfg = config.programs.outvol;
  jsonFormat = pkgs.formats.json { };

  outvol = pkgs.swiftPackages.stdenv.mkDerivation {
    pname = "outvol";
    version = "0.1.0";
    src = ../../tools/outvol;

    nativeBuildInputs = [ pkgs.swift ];

    buildPhase = ''
      runHook preBuild
      swiftc -O -o outvol outvol.swift
      runHook postBuild
    '';

    installPhase = ''
      runHook preInstall
      install -Dm755 outvol $out/bin/outvol
      runHook postInstall
    '';

    meta = {
      description = "Change the output volume through a multi-output device and show the change in a HUD";
      platforms = lib.platforms.darwin;
      mainProgram = "outvol";
    };
  };

  # A store path in karabiner.json dangles after the next switch; see
  # shared/programs/mtg-minutes.nix.
  outvolBin = "/etc/profiles/per-user/${config.home.username}/bin/outvol";

  # Matched on consumer_key_code, which is what the media keys send, and what
  # F10-F12 become once Karabiner's fn_function_keys has run (complex
  # modifications are applied after it).
  manipulator = key: action: {
    type = "basic";
    from = {
      consumer_key_code = key;
      modifiers.optional = [ "any" ];
    };
    to = [{ shell_command = "${outvolBin} ${action}"; }];
  };

  karabinerRule = {
    title = "outvol (multi-output volume)";
    rules = [{
      description = "音量キーを outvol に渡す(複数出力装置でも音量を変えられる)";
      manipulators = [
        (manipulator "volume_increment" "up")
        (manipulator "volume_decrement" "down")
        (manipulator "mute" "mute")
      ];
    }];
  };
in
{
  options.programs.outvol = {
    enable = lib.mkEnableOption ''
      outvol, which adjusts the volume of each sub-device of a multi-output
      device (macOS gives the multi-output device itself no volume)
    '';

    karabiner.enable = lib.mkEnableOption ''
      a Karabiner rule that sends the volume keys to outvol. Dropping it in
      place is not enough: enable it once from the Karabiner GUI
    '';
  };

  config = lib.mkIf cfg.enable {
    home.packages = [ outvol ];

    # Enabling from the GUI copies the rule into karabiner.json, so after a
    # change here the rule has to be removed and added again there.
    home.file = lib.mkIf cfg.karabiner.enable {
      ".config/karabiner/assets/complex_modifications/outvol.json".source =
        jsonFormat.generate "karabiner-outvol.json" karabinerRule;
    };
  };
}
