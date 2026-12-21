{ lib, ... }:

let
  k = import ../../lib/karabiner.nix { inherit lib; };

  kiwearRing = k.device { device_address = "5c-ab-22-60-01-cc"; };
  scrollApps = k.frontmostApplication [
    "com.googlecode.iterm2"
    "com.brave.Browser"
    "com.google.Chrome"
    "company.thebrowser.Browser" # Arc
    "com.apple.Safari"
  ];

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
        description = "KiWear Ring: iTerm とブラウザでは音量キーを page down/up に";
        manipulators = [
          (consumerToKey [ kiwearRing scrollApps ] "volume_increment" "page_down")
          (consumerToKey [ kiwearRing scrollApps ] "volume_decrement" "page_up")
        ];
      }
    ];
  };
}
