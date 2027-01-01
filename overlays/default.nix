{
  patch,
  pkg,
}:
final: prev:
let
  inherit (prev) lib;
in
{
  # vaa 0.2.1 still uses the legacy [tool.flit.metadata] table and deal
  # requires flit_core<4, both of which flit-core 4 rejects. Keep building
  # them with the 3.x backend.
  python314 = prev.python314.override {
    packageOverrides = pfinal: pprev: {
      vaa = pprev.vaa.overridePythonAttrs (_old: {
        nativeBuildInputs = [ pfinal.flit-core_3 ];
      });
      deal = pprev.deal.overridePythonAttrs (_old: {
        build-system = [ pfinal.flit-core_3 ];
      });
    };
  };

  linuxPackages_latest = prev.linuxPackages_latest.extend (
    final': prev': {
      opensnitch-ebpf = prev'.opensnitch-ebpf.overrideAttrs (prev'': {
        preBuild = prev''.preBuild or "" + ''
          makeFlagsArray+=(EXTRA_FLAGS="-Wno-microsoft-anon-tag -fms-extensions")
        '';
      });
    }
  );

  ksmwrap64 = final.callPackage (pkg /ksmwrap) { suffix = "64"; };
  ksmwrap32 = final.pkgsi686Linux.callPackage (pkg /ksmwrap) { suffix = "32"; };
  ksmwrap = final.writeShellScriptBin "ksmwrap" ''
    exec env LD_PRELOAD=$LD_PRELOAD:${final.ksmwrap64}/bin/ksmwrap64.so${
      lib.optionalString (
        final.stdenv.hostPlatform.system == "x86_64-linux"
      ) ":${final.ksmwrap32}/bin/ksmwrap32.so"
    } "$@"
  '';

  udp-reverse-tunnel = final.callPackage (pkg /udp-reverse-tunnel) { };

  duperemove = prev.duperemove.overrideAttrs (prevAttrs: {
    src = final.fetchFromGitHub {
      owner = "markfasheh";
      repo = "duperemove";
      rev = "897a222e731cc9dccc7ae4d6065034b561201c5c";
      hash = "sha256-/MkbR2lOxC/3kXrHqkkL7ngvCILutJpScNxfIx+CdDU=";
    };

    patches = (prevAttrs.patches or [ ]) ++ [
      (patch /duperemove/slop.patch)
    ];
  });

  snapps = final.callPackage (pkg /snapps) { };

  mosh = prev.mosh.overrideAttrs (prevAttrs: {
    postPatch = (prevAttrs.postPatch or "") + ''
      substituteInPlace src/frontend/stmclient.h --replace-fail "if ( predict_mode )" "if ( false )"
      substituteInPlace src/frontend/terminaloverlay.h --replace-fail "display_preference( Adaptive )" "display_preference( Experimental )"
    '';
  });

  bottles = prev.bottles.override {
    removeWarningPopup = true;
  };

  reasonix = final.callPackage (pkg /reasonix) { };

  uutils-findutils = prev.uutils-findutils.overrideAttrs (prevAttrs: {
    nativeBuildInputs = (prevAttrs.nativeBuildInputs or [ ]) ++ [ final.pkg-config ];
    buildInputs = (prevAttrs.buildInputs or [ ]) ++ [ final.oniguruma ];
  });

  distrobox = final.callPackage (pkg /distrobox) { inherit patch; };

  dash-to-panel-patched = final.callPackage (pkg /gnome-extensions/dash-to-panel-patched) {
    inherit patch;
  };

  appindicator-tooltip = final.callPackage (pkg /gnome-extensions/appindicator-tooltip) {
    inherit patch;
  };

  clipboard-indicator = final.callPackage (pkg /gnome-extensions/clipboard-indicator) { };
  display-per-monitor = final.callPackage (pkg /gnome-extensions/display-per-monitor) { };

  adjust-display-brightness = final.callPackage (pkg /gnome-extensions/adjust-display-brightness) {
    inherit patch;
  };

  lsfg-vk = prev.lsfg-vk.overrideAttrs (prevAttrs: {
    version = "2.1.0-rc1";

    src = final.fetchgit {
      url = "https://git.lsfg-vk.dev/lsfg-vk.git";
      rev = "fdd6e9bf5936cf2dc8666df8151bea972e8a8b86";
      hash = "sha256-GCKspJCVNCc/ziwCjcFJ8Q2LC5yYL2aUcsCuZ+F2Ajc=";
    };

    postInstall = ''
      substituteInPlace "$out/share/vulkan/implicit_layer.d/VkLayer_LSFGVK_frame_generation.json" \
        --replace-fail "liblsfg-vk-layer.so" "$out/lib/liblsfg-vk-layer.so"
    '';

    nativeBuildInputs = prevAttrs.nativeBuildInputs ++ [
      final.qt6.wrapQtAppsHook
    ];

    buildInputs = prevAttrs.buildInputs ++ [
      final.qt6.qtbase
      final.qt6.qtdeclarative
    ];

    cmakeFlags = [
      (lib.cmakeFeature "LSFGVK_BUILD_UI" "ON")
    ];
  });

  gamescope = prev.gamescope.overrideAttrs (prevAttrs: {
    src = final.fetchFromGitHub {
      owner = "ValveSoftware";
      repo = "gamescope";
      rev = "f4e3e13c24109a44177348c9c5db33ab89535168";
      fetchSubmodules = true;
      hash = "sha256-GxRX0qcSQUU4PB1rl93jCS6d51XIDbhQCaJBZ1AljqM=";
    };
    patches = (prevAttrs.patches or [ ]) ++ [ (patch /gamescope/fsr1lite-ls1.patch) ];
  });

  /*
    kdePackages = prev.kdePackages.overrideScope (
      kfinal: kprev: {
        kwin = kprev.kwin.overrideAttrs (prevAttrs: {
          patches = (prevAttrs.patches or [ ]) ++ [ (patch /kwin/lazy-render-device.patch) ];
        });
      }
    );
  */

  swapspace = prev.swapspace.overrideAttrs (prev: {
    patches = (prev.patches or [ ]) ++ [ (patch /swapspace/slop.patch) ];
  });
}
