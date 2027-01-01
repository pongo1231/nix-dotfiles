args:
{
  inputs,
  user,
  module,
  pkgs,
  lib,
  patch,
  ...
}:
{
  imports = [
    inputs.nix-index-database.homeModules.nix-index
    inputs.omp.homeManagerModules.default

    ../nix.nix
    ../overlay.nix
    ../sops.nix

    ./helpers.nix
    #./suspender.nix
    ./micro.nix
    ./replaceDependencies.nix
  ];

  pongo = args;

  home = {
    username = user;
    homeDirectory = "/home/${user}";

    stateVersion = "25.11";

    sessionVariables.EDITOR = "micro";

    packages = with pkgs; [
      btop
      p7zip
      pciutils
      killall
      lsof
      powertop
      wget
      smartmontools
      usbutils
      unrar
      file
      gdu
      e2fsprogs
      nix-tree
      gptfdisk
      iotop
      nvd
      manix
      deadnix
      nurl
      statix
      duperemove
      compsize
      git-extras
      reptyr
      (inputs.nix-alien.packages.${pkgs.stdenv.hostPlatform.system}.nix-alien.override {
        python3 = pkgs.python3;
      })
      ps_mem
      procps
      borgbackup
      dix
      bubblewrap
      nixos-shell
      udp-reverse-tunnel
      psmisc
    ];
  };

  programs = {
    fzf = {
      enable = true;
      tmux.enableShellIntegration = true;
    };

    git = {
      enable = true;
      lfs.enable = true;

      settings = {
        pull.rebase = true;
        am.threeWay = true;
      };
    };

    nix-index-database.comma.enable = true;

    tmux = {
      enable = true;
      clock24 = true;
      extraConfig = ''
        set -ga terminal-overrides ',xterm*:smcup@:rmcup@'
      '';
    };

    direnv = {
      enable = true;
    };

    omp = {
      enable = lib.mkDefault true;
      package = inputs.omp.packages.${pkgs.stdenv.hostPlatform.system}.default.overrideAttrs (prev: {
        patches = (prev.patches or [ ]) ++ [
          (patch /omp/001-pr23358-deepseek-midturn-kv-prefix.patch)
          (patch /omp/002-pr24578-idle-compaction-cache-retention.patch)
          (patch /omp/003-pr23918-handoff-summary-max-tokens.patch)
        ];
      });
      settings = {
        startup = {
          quiet = true;
          checkUpdate = false;
        };
        hideThinkingBlock = true;

        theme.dark = "titanium";
        symbolPreset = "unicode";
        composer.shape = "band";
        modelRoles.default = "deepseek/deepseek-flash";
        memory.backend = "mnemopi";
        autolearn.enabled = true;
        setupVersion = 2;
      };
    };
  };

  services.ssh-agent = {
    enable = true;
    defaultMaximumIdentityLifetime = 60;
  };

  xdg.configFile =
    (lib.mapAttrs' (name: flake: {
      name = "nix/inputs/${name}";
      value.source = flake.outPath;
    }) inputs)
    // {
      "distrobox/distrobox.conf".text = ''
        container_image="docker.io/library/archlinux"
        #non_interactive="1"
      '';
    };

  fonts.fontconfig.enable = false;
}
