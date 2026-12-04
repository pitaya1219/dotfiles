{ config, lib, ... }:

let
  home = config.home.homeDirectory;
in
{
  # The team identifiers the run needs are in
  # ~/.config/elec-team-activity-digest/config.json, written by hand and kept
  # out of this repository; without that file the job exits 0 and does nothing.
  launchd.agents.elec-team-activity-digest = {
    enable = true;
    config = {
      Label = "si.f5.pitaya.elec-team-activity-digest";
      ProgramArguments = [
        "/bin/bash"
        "${home}/.agent/skills/elec-team-activity-digest/scripts/digest.sh"
        "daily"
      ];
      EnvironmentVariables = {
        HOME = home;
        # launchd starts agents with only the system PATH, where claude, gh,
        # jq and python3 from the Nix profile are all missing.
        PATH = lib.concatStringsSep ":" [
          "${home}/.nix-profile/bin"
          "/etc/profiles/per-user/${config.home.username}/bin"
          "/run/current-system/sw/bin"
          "/usr/local/bin"
          "/usr/bin"
          "/bin"
          "/usr/sbin"
          "/sbin"
        ];
        NODE_EXTRA_CA_CERTS = "/Library/Application Support/Netskope/STAgent/data/nscacert_combined.pem";
      };
      # A Mac asleep at this time runs the job on wake.
      StartCalendarInterval = map (weekday: { Weekday = weekday; Hour = 8; Minute = 30; }) [ 1 2 3 4 5 ];
      StandardOutPath = "${home}/.config/elec-team-activity-digest/logs/launchd.log";
      StandardErrorPath = "${home}/.config/elec-team-activity-digest/logs/launchd.log";
    };
  };
}
