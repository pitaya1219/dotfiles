{ config, pkgs, lib, ... }:

let
  cfg = config.programs.outvol;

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

  manipulator = from: action: {
    type = "basic";
    inherit from;
    to = [{ shell_command = "${outvolBin} ${action}"; }];
  };

  # Complex modifications run before fn_function_keys, so on Apple-style
  # keyboards (the built-in one, and the AZIO in Apple mode) the volume keys
  # still arrive here as F10-F12; EventViewer shows them after conversion and
  # is misleading. Bare F10-F12 are taken on the assumption that "Use F1, F2,
  # etc. keys as standard function keys" is off; with fn held they fall
  # through to fn_function_keys and stay F-keys.
  functionKey = key: action: manipulator {
    key_code = key;
    modifiers.optional = [ "shift" "control" "option" "command" "caps_lock" ];
  } action;

  # Keyboards that send media keys as consumer usages directly.
  consumerKey = key: action: manipulator {
    consumer_key_code = key;
    modifiers.optional = [ "any" ];
  } action;

  karabinerRule = {
    description = "音量キーを outvol に渡す(複数出力装置でも音量を変えられる)";
    manipulators = [
      (functionKey "f12" "up")
      (functionKey "f11" "down")
      (functionKey "f10" "mute")
      (consumerKey "volume_increment" "up")
      (consumerKey "volume_decrement" "down")
      (consumerKey "mute" "mute")
    ];
  };
in
{
  imports = [ ./karabiner.nix ];

  options.programs.outvol = {
    enable = lib.mkEnableOption ''
      outvol, which adjusts the volume of each sub-device of a multi-output
      device (macOS gives the multi-output device itself no volume)
    '';

    karabiner.enable = lib.mkEnableOption ''
      a Karabiner rule that sends the volume keys to outvol
    '';
  };

  config = lib.mkIf cfg.enable {
    home.packages = [ outvol ];

    # Last, so rules that narrow the volume keys to an app or device win.
    programs.karabiner = lib.mkIf cfg.karabiner.enable {
      enable = true;
      rules = lib.mkAfter [ karabinerRule ];
    };
  };
}
