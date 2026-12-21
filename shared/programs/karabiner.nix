{ config, pkgs, lib, ... }:

let
  cfg = config.programs.karabiner;
  jsonFormat = pkgs.formats.json { };

  karabiner-rules = pkgs.writeShellApplication {
    name = "karabiner-rules";
    # nix-instantiate comes from the system nix on PATH.
    runtimeInputs = with pkgs; [ jq coreutils gnused nixfmt ];
    text = builtins.readFile ../../tools/karabiner-rules/karabiner-rules.sh;
  };
in
{
  options.programs.karabiner = {
    enable = lib.mkEnableOption ''
      Karabiner-Elements complex modification rules declared in Nix and
      written into the selected profile of karabiner.json
    '';

    rules = lib.mkOption {
      type = lib.types.listOf jsonFormat.type;
      default = [ ];
      description = ''
        Complex modification rules, each an attrset with `description` and
        `manipulators` as in karabiner.json. Karabiner uses the first
        manipulator that matches, so order matters: a rule narrowed by app or
        device has to come before a catch-all for the same key. Catch-alls
        should be added with `lib.mkAfter`.

        `description` identifies a rule and must be unique: see
        tools/karabiner-rules/karabiner-rules.sh.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    home.packages = [ karabiner-rules ];

    # karabiner.json is rewritten by the app, so it cannot be a store symlink.
    home.activation.karabinerRules = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
      run ${karabiner-rules}/bin/karabiner-rules apply ${jsonFormat.generate "karabiner-rules.json" cfg.rules}
    '';
  };
}
