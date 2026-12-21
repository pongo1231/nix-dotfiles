{
  inputs,
  patch,
  pkg,
  config,
  pkgs,
  lib,
  ...
}:
let
  cfg = config.pongo.pongoKernel;

  adios = pkgs.callPackage (pkg /adios-iosched) {
    kernel = config.boot.kernelPackages.kernel;
    inherit (config.boot.kernelPackages) kernelModuleMakeFlags;
  };
in
{
  options.pongo.pongoKernel = {
    enable = lib.mkOption {
      type = lib.types.bool;
      default = true;
    };

    crossCompile = lib.mkOption {
      type = lib.types.nullOr lib.types.attrs;
      default = null;
    };
  };

  config = lib.mkIf cfg.enable {
    nixpkgs.overlays = [
      (final: prev: {
        linuxPackages_pongo =
          let
            llvmBuild =
              if cfg.crossCompile != null then
                inputs.nixpkgs.legacyPackages.${cfg.crossCompile.host}.llvmPackages_latest
              else
                inputs.nixpkgs-kernel.legacyPackages.${pkgs.stdenv.hostPlatform.system}.llvmPackages_latest;
            pkgs' =
              if cfg.crossCompile != null then
                inputs.nixpkgs-kernel.legacyPackages.${cfg.crossCompile.host}.pkgsCross.${cfg.crossCompile.target}
              else
                inputs.nixpkgs-kernel.legacyPackages.${pkgs.stdenv.hostPlatform.system};
          in
          pkgs'.linuxPackages_testing.extend (
            final': prev': {
              kernel =
                let
                  llvmTarget = pkgs'.llvmPackages_latest;
                in
                prev'.kernel.override {
                  inherit (llvmTarget) stdenv;
                  inherit (pkgs') pkgsBuildBuild;

                  ignoreConfigErrors = true;

                  extraMakeFlags = [
                    "CC=${llvmBuild.clang-unwrapped}/bin/clang"
                    "LD=${llvmBuild.lld}/bin/ld.lld"
                    "AR=${llvmBuild.llvm}/bin/llvm-ar"
                    "NM=${llvmBuild.llvm}/bin/llvm-nm"
                    "STRIP=${llvmBuild.llvm}/bin/llvm-strip"
                    "OBJCOPY=${llvmBuild.llvm}/bin/llvm-objcopy"
                    "OBJDUMP=${llvmBuild.llvm}/bin/llvm-objdump"
                    "READELF=${llvmBuild.llvm}/bin/llvm-readelf"
                    "KCFLAGS=-DAMD_PRIVATE_COLOR"
                  ];

                  argsOverride =
                    let
                      version = "7.4-git";
                    in
                    {
                      inherit version;
                      modDirVersion = "7.4.0";
                      src = pkgs.fetchgit {
                        url = "https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git";
                        rev = "64d0b2eb8742862beb59c400a33fafcf924f1165";
                        hash = "sha256-ihQbekrOAqtr1ChBZ7q5SHp/hmGrNdoPyZpmMSa7n1c=";
                      };
                    };
                };
            }
          );
      })
    ];

    boot = {
      kernelPackages = pkgs.linuxPackages_pongo;

      kernelPatches = [
        {
          name = "base";
          patch = null;
          extraConfig = ''
            CFI y
            UBSAN y
            UBSAN_TRAP y
            UBSAN_BOUNDS y
            UBSAN_BOOL n
            UBSAN_ENUM n
            BTRFS_EXPERIMENTAL y
            DEBUG_INFO_BTF_INLINE n
            ANDROID_BINDER_IPC_RUST y
            DRM_GUD n
            AD4130 n
          '';
        }
        {
          name = "linux-next 7.5 integration (2026-12-18)";
          patch = patch /linux/20261218_linux-next_7_5_integration.patch;
        }
        {
          name = "keep 7.4 final kernel version";
          patch = patch /linux/20261221_keep_7_4_final_version.patch;
        }
        {
          name = "nouveau detach fix";
          patch = patch /linux/nouveau-detach-fix.patch;
        }
        {
          name = "sched: topology-aware cache scheduling (v3)";
          patch = patch /linux/v3_20261029_wujianyong_sched_scale_cache_aware_aggregation_at_llc_granularity.patch;
          extraConfig = ''
            SCHED_CACHE y
          '';
        }
        {
          name = "drm/sched fair policy fixups";
          patch = patch /linux/20260814_tvrtko_ursulin_drm_sched_fair_policy_fixups.patch;
        }
        {
          name = "iommu/amd: clear PerfOpt before disabling IOMMU";
          patch = patch /linux/20261112_iommu_amd_clear_perfopt_before_disable.patch;
        }
        {
          name = "zstd: use x86 feature infrastructure for BMI2 dispatch";
          patch = patch /linux/v3_20260901_usama_arif_zstd_use_x86_feature_infrastructure_for_bmi2_dispatch.patch;
        }
        {
          name = "lib/lz4: stop forking upstream LZ4, vendor it";
          patch = patch /linux/v4_20260925_michal_wilczynski_lib_lz4_stop_forking_upstream_lz4_vendor_it.patch;
        }
        {
          name = "sched: improving latency of short slice tasks (v4)";
          patch = patch /linux/v4_20261211_vincent_guittot_improving_latency_of_short_slice_tasks.patch;
        }
        {
          name = "net: preserve shared-frag annotation, keep ESP out of shared frags";
          patch = patch /linux/20261023_net_preserve_shared_frags.patch;
        }
        {
          name = "security: Sashiko critical/high kernel fixes (2026-12-07)";
          patch = patch /linux/20261207_sashiko_security_series.patch;
        }
        {
          name = "drm/amdgpu: expose APU status via sysfs";
          patch = patch /linux/20261208_amdgpu_apu_sysfs.patch;
        }
        /*
          {
            name = "android: restore the legacy C binder driver";
            patch = patch /linux/20261026_binder_restore_legacy_c_driver.patch;
          }
        */
        {
          name = "mm: read the page cache without folio references (RFC v2)";
          patch = patch /linux/v2_20261104_kiryl_shutsemau_mm_read_page_cache_without_folio_references.patch;
        }
        {
          name = "batch lookups in follow_page_mask() (v5)";
          patch = patch /linux/v5_20261102_riel_batch_lookups_in_follow_page_mask.patch;
        }
        {
          name = "mm: zswap: batch entry freeing";
          patch = patch /linux/20261211_yosry_ahmed_zswap_batch_entry_freeing.patch;
        }
        {
          name = "amd_pmf: opt-in STT limit overrides";
          patch = patch /linux/20261204_amd_pmf_stt_override.patch;
        }
        {
          name = "kbuild: speed up kernel builds (v8)";
          patch = patch /linux/20261214_lorenzo_stoakes_kbuild_speedup_v8.patch;
        }
        {
          name = "drm-misc-next late 7.5 batch";
          patch = patch /linux/20261221_drm_misc_next_late.patch;
        }
        {
          name = "drm: add generic gpu_type sysfs attribute";
          patch = patch /linux/20261209_drm_gpu_type_sysfs.patch;
        }
        {
          name = "kernel build glue: page alloc prototype and xe fence iterator";
          patch = patch /linux/20261221_kernel_build_glue.patch;
        }
      ]
      ++ lib.optionals (pkgs.stdenv.hostPlatform.system == "x86_64-linux") [
        {
          name = "pci: prefer MMCONFIG for config space accesses";
          patch = patch /linux/20261201_josh_triplett_pci_prefer_mmconfig.patch;
        }
        {
          name = "x86_64 levels";
          patch = patch /linux/20260831_eric_naim_arch_x86_add_x86_64_isa_and_zen4_compiler_optimizations_rebased.patch;
          extraConfig = ''
            X86_64_VERSION 3
          '';
        }
      ]
      ++ lib.optionals (pkgs.stdenv.hostPlatform.system == "aarch64-linux") [
        {
          name = "arm64: use clang-compatible inline asm constraints";
          patch = patch /linux/20261209_arm64_barrier_clang_constraints.patch;
        }
        {
          name = "disable panthor";
          patch = null;
          extraConfig = ''
            DRM_PANTHOR n
            DRM_MSM n
            DRM_POWERVR n
          '';
        }
        {
          name = "scsi: include scsi_proto.h in scsi_dbg.h";
          patch = patch /linux/20261221_scsi_dbg_include_proto.patch;
        }
      ];

      kernelParams = [ "cfi=kcfi" ];
    }
    // {
      #extraModulePackages = [ adios ];

      #kernelModules = [ "adios" ];

      #extraModprobeConfig = "alias adios-iosched adios";
    };
  };
}
