{
  inputs,
  config,
  pkgs,
  ...
}:
let
  cross = config.pongo.pongoKernel.crossCompile;

  scxCrossBase = inputs.nixpkgs-kernel.legacyPackages.${cross.host}.pkgsCross.${cross.target};

  # Rust 1.99.1 bootstrap calls remove_file() on a directory while linking
  # stage0's sysroot, then panics with "File exists".
  rustcPatched = scxCrossBase.rust.packages.stable.rustc-unwrapped.overrideAttrs (old: {
    postPatch = (old.postPatch or "") + ''
      substituteInPlace src/bootstrap/src/lib.rs \
        --replace-fail \
          'if let Err(e) = fs::remove_file(dst)' \
          'if dst.is_dir() { t!(fs::remove_dir_all(dst)); } if let Err(e) = fs::remove_file(dst)'
      substituteInPlace src/bootstrap/src/core/build_steps/compile.rs \
        --replace-fail \
          'builder.cp_link_r(&builder.initial_sysroot.join("lib"), &sysroot.join("lib"));' \
          'if sysroot.join("lib").is_symlink() { t!(fs::remove_file(sysroot.join("lib"))); } builder.cp_link_r(&builder.initial_sysroot.join("lib"), &sysroot.join("lib"));'
      substituteInPlace src/bootstrap/src/lib.rs \
        --replace-fail \
          '    pub fn cp_link_r(&self, src: &Path, dst: &Path) {' \
          '    pub fn cp_link_r(&self, src: &Path, dst: &Path) {
        if src == dst { return; }
        if dst.exists() { let _ = fs::remove_file(dst); let _ = fs::remove_dir_all(dst); }
        t!(fs::create_dir_all(dst));'
      substituteInPlace src/bootstrap/src/lib.rs \
        --replace-fail \
          'if t!(f.file_type()).is_dir() {' \
          'if t!(fs::metadata(&path)).is_dir() {'
      substituteInPlace src/bootstrap/src/core/build_steps/compile.rs \
        --replace-fail \
          'if !src_path.exists() && builder.config.llvm_from_ci {' \
          'if !src_path.exists() {'
      substituteInPlace src/bootstrap/src/lib.rs \
        --replace-fail \
          'let mut metadata = t!(src.symlink_metadata(), format!("src = {}", src.display()));' \
          'let Ok(mut metadata) = src.symlink_metadata() else { return; };'
    '';
  });

  scxCross = scxCrossBase.extend (
    final: prev: {
      rust = prev.rust // {
        packages = prev.rust.packages // {
          stable = prev.rust.packages.stable.overrideScope (
            sFinal: sPrev: {
              rustc-unwrapped = rustcPatched;
              rustc = sPrev.rustc.override { rustc-unwrapped = rustcPatched; };
            }
          );
        };
      };
    }
  );

  scxRustscheds = scxCross.scx.rustscheds.overrideAttrs (
    prevAttrs:
    let
      prev = scxCross;
    in
    {
      env = (prevAttrs.env or { }) // {
        # BPF object generation needs a Clang that runs on the
        # x86_64 build host, not the aarch64 target Clang.
        BPF_CLANG = prev.lib.getExe prev.pkgsBuildBuild.llvmPackages_22.clang-unwrapped;
        BPF_BASE_CFLAGS = prev.lib.concatStringsSep " " [
          "-target"
          "bpf"
          "-g"
          "-O2"
          "-Wall"
          "-Wno-compare-distinct-pointer-types"
          "-mcpu=v4"
          "-mllvm"
          "-disable-ldsx"
          "-mllvm"
          "-disable-gotox"
          "-mlittle-endian"
          "-idirafter"
          "${prev.pkgsBuildBuild.llvmPackages_22.clang-unwrapped.lib}/lib/clang/22/include"
        ];
        BPF_EXTRA_CFLAGS_POST_INCL = "-idirafter ${prev.glibc.dev}/include -idirafter ${prev.linuxHeaders}/include -target bpf";
        # glibc's aarch64 asm/ptrace.h uses __u128, but
        # asm-generic/int-ll64.h no longer defines it.
        CFLAGS = "-D__u128=__uint128_t";
        LIBRARY_PATH = prev.lib.concatStringsSep ":" [
          "${prev.buildPackages.elfutils.out}/lib"
          "${prev.buildPackages.zlib.out}/lib"
          "${prev.buildPackages.zstd.out}/lib"
          "${prev.buildPackages.libseccomp.lib}/lib"
        ];
        LIBCLANG_PATH = "${prev.buildPackages.llvmPackages_22.libclang.lib}/lib";
        RUSTFLAGS = "";
        CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUSTFLAGS = prev.lib.concatStringsSep " " [
          "-C link-args=-L${prev.buildPackages.elfutils.out}/lib"
          "-C link-args=-L${prev.buildPackages.zlib.out}/lib"
          "-C link-args=-L${prev.buildPackages.zstd.out}/lib"
          "-C link-args=-L${prev.buildPackages.libseccomp.lib}/lib"
        ];
        CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_RUSTFLAGS = prev.lib.concatStringsSep " " [
          "-C link-args=-L${prev.elfutils.out}/lib"
          "-C link-args=-L${prev.zlib.out}/lib"
          "-C link-args=-L${prev.zstd.out}/lib"
          "-C link-args=-L${prev.libseccomp.lib}/lib"
        ];
      };

      # Cargo/link scripts need libelf/zstd on the build host...
      nativeBuildInputs = (prevAttrs.nativeBuildInputs or [ ]) ++ [
        prev.buildPackages.elfutils.out
        prev.buildPackages.zlib.out
        prev.buildPackages.zstd.out
        prev.buildPackages.libseccomp.lib
      ];

      # ...and the target libraries for the final aarch64 link.
      buildInputs = (prevAttrs.buildInputs or [ ]) ++ [
        prev.elfutils.out
        prev.zlib.out
        prev.zstd.out
        prev.libseccomp.lib
      ];

      postPatch = (prevAttrs.postPatch or "") + ''
        substituteInPlace rust/scx_cargo/src/bpf_builder.rs \
          --replace-fail '.chain(["-target".into(), "bpf".into()].iter()),' '.filter(|arg| !arg.starts_with("-mcpu") && !arg.starts_with("-mllvm") && !arg.starts_with("-mlittle") && !arg.starts_with("-disable-ldsx") && !arg.starts_with("-disable-gotox") && arg.as_str() != "-target" && arg.as_str() != "bpf"),'
      '';
    }
  );
in
{
  services.scx-loader.schedsPackages = [ scxRustscheds ];

  fileSystems."/" = {
    device = "/dev/mmcblk0p2";
    fsType = "ext4";
    options = [
      "noatime"
      "lazytime"
    ];
  };

  boot = {
    loader = {
      systemd-boot.enable = false;
      generic-extlinux-compatible.enable = true;
    };

    kernelParams = [ "mitigations=off" ];
  };

  hardware.enableRedistributableFirmware = true;

  networking = {
    networkmanager.enable = false;
    wireless.iwd.enable = true;
  };

  environment.systemPackages = with pkgs; [ btrfs-progs ];
}
