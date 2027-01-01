gpus:
{
  lib,
  pkgs,
  ...
}@args:
{
  imports = map (x: import (./. + "/${x}.nix") (args // { inherit gpus; })) gpus;

  programs.fish.shellAliases.nvstatus = "cat /sys/bus/pci/devices/0000:01:00.0/power/runtime_status";

  environment.systemPackages = with pkgs; lib.optional (gpus != [ ]) nvtop;
}
