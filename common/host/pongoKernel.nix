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
                      modDirVersion = "7.4.0-rc7";
                      src = pkgs.fetchFromGitHub {
                        owner = "torvalds";
                        repo = "linux";
                        rev = "f44a4fe50d4b32a2724e239ebdfacb150f0159a3";
                        hash = "sha256-6BJB4/nuyOzaUzTk6626utturPD/LIG/t1Qu3PGlX7U=";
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
          name = "nouveau detach fix";
          patch = patch /linux/nouveau-detach-fix.patch;
        }
        {
          name = "sched: topology-aware cache scheduling";
          patch = patch /linux/v2_20260827_wujianyong_sched_scale_cache_aware_aggregation_at_llc_granularity_rebased.patch;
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
          name = "zram: redesign zcomp and rework backends";
          patch = patch /linux/v7_20261009_sergey_senozhatsky_zram_redesign_zcomp_and_rework_backends.patch;
        }
        {
          name = "lib/lz4: stop forking upstream LZ4, vendor it";
          patch = patch /linux/v4_20260925_michal_wilczynski_lib_lz4_stop_forking_upstream_lz4_vendor_it.patch;
        }
        {
          name = "lib/zlib: update DEFLATE to zlib 1.2.3";
          patch = patch /linux/20261206_linux_7_5_zlib_1_2_3.patch;
        }
        {
          name = "sched: improving latency of short slice tasks (rebased)";
          patch = patch /linux/v2_20261002_vincent_guittot_improving_latency_of_short_slice_tasks_rebased.patch;
        }
        {
          name = "sched: short slice re-anchors for the newer base";
          patch = patch /linux/20261023_vincent_short_slice_reanchors.patch;
        }
        {
          name = "mm/mglru: frequency guided promotion (MGLRU-FG)";
          patch = patch /linux/v4_20261015_kairui_song_mm_mglru_frequency_guided_promotion_and_flag_cleanup.patch;
        }
        {
          name = "mm/zswap: batch the writeback IO";
          patch = patch /linux/20261007_alexandre_ghiti_mm_zswap_batch_the_writeback_io.patch;
        }
        {
          name = "mm/zsmalloc: redesign object alloc API";
          patch = patch /linux/20261111_sergey_senozhatsky_zsmalloc_redesign_object_alloc_api.patch;
        }
        {
          name = "mm: zswap: batch entry freeing";
          patch = patch /linux/20261211_yosry_ahmed_zswap_batch_entry_freeing.patch;
        }
        {
          name = "mm/vmalloc: keep drain_vmap_work off vmap metadata cache lines";
          patch = patch /linux/20261027_mm_vmalloc_drain_work_cacheline.patch;
        }
        {
          name = "net: preserve shared-frag annotation, keep ESP out of shared frags";
          patch = patch /linux/20261023_net_preserve_shared_frags.patch;
        }
        {
          name = "ip tunnels: enable BIG TCP packets";
          patch = patch /linux/20261207_ip_tunnels_big_tcp.patch;
        }
        {
          name = "md/raid5: grow stripe hash table with stripe cache";
          patch = patch /linux/20261116_miroslav_cimerman_md_raid5_grow_stripe_hashtbl.patch;
        }
        {
          name = "security: Sashiko critical/high kernel fixes (2026-12-07)";
          patch = patch /linux/20261207_sashiko_security_series.patch;
        }
        /*
          {
            name = "android: restore the legacy C binder driver";
            patch = patch /linux/20261026_binder_restore_legacy_c_driver.patch;
          }
        */
        {
          name = "mm: read the page cache without folio references (RFC v1)";
          patch = patch /linux/20261019_kiryl_shutsemau_mm_read_page_cache_without_folio_references.patch;
        }
        {
          name = "batch lookups in follow_page_mask()";
          patch = patch /linux/v3_20260810_riel_batch_lookups_in_follow_page_mask.patch;
        }
        {
          name = "lib/crypto: x86/chacha: 16-block AVX-512";
          patch = patch /linux/v2_20261025_antonio_quartulli_chacha_16block_avx512.patch;
        }
        {
          name = "kernel build fixes for 7.4-rc4";
          patch = patch /linux/20261127_kernel_rc4_build_fixes.patch;
        }
        {
          name = "amd_pmf: opt-in STT limit overrides";
          patch = patch /linux/20261204_amd_pmf_stt_override.patch;
        }
        {
          name = "kbuild: speed up kernel builds (v8)";
          patch = patch /linux/20261214_lorenzo_stoakes_kbuild_speedup_v8.patch;
        }
      ]
      ++ lib.optionals (pkgs.stdenv.hostPlatform.system == "x86_64-linux") [
        {
          name = "raid6: use normal stores in x86 x4 xor_syndrome";
          patch = patch /linux/20261207_raid6_x86_normal_stores.patch;
        }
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
