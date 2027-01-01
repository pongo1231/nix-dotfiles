{
  inputs,
  pkgs,
  lib,
  ...
}:
{
  imports = [
    ./mesa_git.nix
  ];

  boot = {
    kernelModules = [
      "ntsync"
      "i2c-dev"
    ];

    plymouth.enable = lib.mkDefault true;
  };

  hardware = {
    enableRedistributableFirmware = true;

    graphics = {
      enable = true;

      extraPackages = with pkgs; [ lsfg-vk ];
    };

    xpadneo.enable = true;
  };

  services = {
    xserver.xkb.layout = "de";

    scx-loader.config.default_sched = "scx_lavd";

    pipewire = {
      enable = true;
      alsa.enable = true;
      pulse.enable = true;
    };

    flatpak.enable = true;

    seatd.enable = true;

    fwupd.enable = true;

    power-profiles-daemon.enable = true;

    kmscon.config.hwaccel = true;

    udev.packages = [ pkgs.ddcutil ];
  };

  virtualisation.waydroid.enable = true;

  xdg.portal = {
    enable = true;
    xdgOpenUsePortal = true;
  };

  environment.systemPackages =
    with pkgs;
    [
      #systemdgenie
      ddcutil
    ]
    ++ (import ../lsfgScripts.nix pkgs);
}
