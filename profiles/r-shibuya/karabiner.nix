{ lib, ... }:

let
  k = import ../../lib/karabiner.nix { inherit lib; };

  kiwearRing = k.device { device_address = "5c-ab-22-60-01-cc"; };
  iterm = k.frontmostApplication [ "com.googlecode.iterm2" ];

  consumerToKey = conditions: from: to: {
    type = "basic";
    from = {
      consumer_key_code = from;
      modifiers.optional = [ "any" ];
    };
    to = [{ key_code = to; }];
    inherit conditions;
  };
in
{
  imports = [ ../../shared/programs/karabiner.nix ];

  programs.karabiner = {
    enable = true;
    rules = [
      {
        description = "KiWear Ring: iTerm では音量キーを page up/down に";
        manipulators = [
          (consumerToKey [ kiwearRing iterm ] "volume_increment" "page_up")
          (consumerToKey [ kiwearRing iterm ] "volume_decrement" "page_down")
        ];
      }
    ];
  };
}
