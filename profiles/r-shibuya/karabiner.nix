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
  iterm = k.frontmostApplication [ "com.googlecode.iterm2" ];

  herdrPrefixed = key: [
    { key_code = "b"; modifiers = [ "left_control" ]; }
    { key_code = key; }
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
      {
        description = "KiWear Ring: iTerm ではホイール上下を ↑/↓、左右を herdr の前後タブに";
        manipulators = [
          {
            type = "mouse_motion_and_wheel_to_key";
            from.source = "vertical_wheel";
            to = {
              up = [{ key_code = "up_arrow"; }];
              down = [{ key_code = "down_arrow"; }];
            };
            conditions = [ kiwearRing iterm ];
          }
          {
            type = "mouse_motion_and_wheel_to_key";
            # One swipe produces several deltas; without a longer cooldown it
            # skips more than one tab.
            from = {
              source = "horizontal_wheel";
              cooldown_milliseconds = 500;
            };
            to = {
              left = herdrPrefixed "p";
              right = herdrPrefixed "n";
            };
            conditions = [ kiwearRing iterm ];
          }
        ];
      }
    ];
  };
}
