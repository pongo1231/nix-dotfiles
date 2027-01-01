{
  config,
  inputs,
  lib,
  patch,
  pkgs,
  ...
}:
let
  cfg = config.pongo.omp;

  ompPatches = [
    (patch /omp/001-pr23358-deepseek-midturn-kv-prefix.patch)
    (patch /omp/002-pr24578-idle-compaction-cache-retention.patch)
    (patch /omp/003-pr23918-handoff-summary-max-tokens.patch)
    (patch /omp/004-cross-compile-target.patch)
  ];

  patchOmp =
    package:
    package.overrideAttrs (prev: {
      patches = (prev.patches or [ ]) ++ ompPatches;
    });

  nativePackage = patchOmp inputs.omp.packages.${pkgs.stdenv.hostPlatform.system}.default;

  crossPackage =
    let
      buildPkgs = inputs.nixpkgs.legacyPackages.${cfg.crossCompile.host};
      crossPkgs = buildPkgs.pkgsCross.${cfg.crossCompile.target};
      targetPkgs = inputs.nixpkgs.legacyPackages.${crossPkgs.stdenv.hostPlatform.system};
      targetPlatform = crossPkgs.stdenv.hostPlatform;

      ompSrc = inputs.omp.outPath;
      ompInputs = inputs.omp.inputs;

      nixBunSrc = ompInputs.nix-bun.outPath;
      bunSources = "${nixBunSrc}/versions/1.5.0.json";
      mkBun = p: p.callPackage "${nixBunSrc}/package.nix" { sourcesFile = bunSources; };
      bunBuild = mkBun buildPkgs;
      bunTarget = mkBun crossPkgs;
      mkBunRuntime =
        bun:
        buildPkgs.callPackage "${ompSrc}/nix/bun-runtime.nix" {
          inherit bun;
        };
      bunRuntimeBuild = mkBunRuntime bunBuild;
      bunRuntimeTarget = mkBunRuntime bunTarget;
      bun2nix = ompInputs.bun2nix.packages.${cfg.crossCompile.host}.bun2nix;

      # crane needs a spliced toolchain for cross builds, plus the target std
      # component, which upstream's rust-toolchain.toml does not list.
      upstreamToolchain =
        (builtins.fromTOML (builtins.readFile "${ompSrc}/rust-toolchain.toml")).toolchain;
      rustTarget = targetPlatform.rust.rustcTarget;
      rustToolchainFor =
        p:
        (ompInputs.rust-overlay.lib.mkRustBin { } p).fromRustupToolchain (
          upstreamToolchain
          // {
            targets = lib.unique (upstreamToolchain.targets ++ [ rustTarget ]);
          }
        );
      craneBase = (ompInputs.crane.mkLib crossPkgs).overrideToolchain rustToolchainFor;
      crane = craneBase // {
        buildPackage =
          args:
          craneBase.buildPackage (
            args
            // {
              installPhaseCommand = lib.replaceStrings [ "target/release/" ] [ "target/${rustTarget}/release/" ] (
                args.installPhaseCommand or ""
              );
            }
          );
      };

      # pkgsCross does not splice nativeBuildInputs, so build-time tools must
      # come from the build package set.
      buildOverrides = {
        cmake = buildPkgs.cmake;
        ninja = buildPkgs.ninja;
        pkg-config = buildPkgs.pkg-config;
        rustPlatform = buildPkgs.rustPlatform;
        stdenvNoCC = buildPkgs.stdenvNoCC;
        unzip = buildPkgs.unzip;
      };
      crossCallPackage =
        fn: args:
        let
          f = if lib.isFunction fn then fn else import fn;
          overrides = lib.filterAttrs (name: _: builtins.functionArgs f ? ${name}) buildOverrides;
        in
        crossPkgs.callPackage f (args // overrides);

      crossTarget =
        if targetPlatform.isLinux && targetPlatform.isAarch64 then
          "linux-arm64"
        else
          throw "omp: unsupported cross-compile target ${cfg.crossCompile.target}";

      baseOmp = crossPkgs.callPackage "${ompSrc}/nix/package.nix" {
        source = ompSrc;
        bun = bunBuild;
        inherit bun2nix;
        craneLib = crane;
        callPackage = crossCallPackage;
        # Reuse the cached native aarch64 runtime libraries instead of
        # cross-building the whole audio stack from source.
        libpulseaudio = targetPkgs.libpulseaudio;
        alsa-lib = targetPkgs.alsa-lib;
        pipewire = targetPkgs.pipewire;
        withFatLto = false;
      };
    in
    patchOmp (
      baseOmp.overrideAttrs (prev: {
        env = prev.env // {
          CROSS_TARGET = crossTarget;
        };
        buildPhase =
          lib.replaceStrings [ "${bunRuntimeBuild}/libexec/bun" ] [ "${bunRuntimeTarget}/libexec/bun" ]
            prev.buildPhase;
        installPhase =
          lib.replaceStrings
            [ "packages/coding-agent/dist/omp" ]
            [ "packages/coding-agent/dist/omp-${crossTarget}" ]
            prev.installPhase;
        # Cross stdenv disables doInstallCheck, which would skip upstream's
        # preInstallCheck DT_VERDEF fix; run it as a postPhase instead.
        postPhases = "ompFixPhase";
        ompFixPhase = prev.preInstallCheck;
      })
    );
in
{
  options.pongo.omp.crossCompile = lib.mkOption {
    type = lib.types.nullOr lib.types.attrs;
    default = null;
  };

  config = lib.mkIf config.programs.omp.enable {
    programs.omp.package = if cfg.crossCompile != null then crossPackage else nativePackage;
  };
}
