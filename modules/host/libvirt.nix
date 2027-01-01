{
  patch,
  pkgs,
  ...
}:
let
  yttriumVirglrenderer = pkgs.virglrenderer.overrideAttrs (prev: {
    patches = (prev.patches or [ ]) ++ [
      (patch /virglrenderer/yttrium-venus-shared-resources.patch)
    ];
  });

  yttriumQemu =
    (pkgs.qemu_kvm.override {
      virglrenderer = yttriumVirglrenderer;
    }).overrideAttrs
      (prev: {
        patches = (prev.patches or [ ]) ++ [
          (patch /qemu/qemu-11.1.2-yttrium.patch)
          (patch /qemu/qemu-11.1.2-spice-headless.patch)
          (patch /qemu/qemu-11.1.2-sdl2-touch.patch)
          (patch /qemu/qemu-11.1.2-sdl2-fullscreen.patch)
          (patch /qemu/qemu-11.1.2-virtio-multitouch-abs.patch)
          (patch /qemu/qemu-11.1.2-virtio-multitouch-res.patch)
        ];
      });
in
{
  virtualisation = {
    libvirtd = {
      enable = true;
      /*
        package = pkgs.libvirt.overrideAttrs (prev: {
          patches = (prev.patches or [ ]) ++ [
            (patch /libvirt/libvirt-11.0.0-venus2.patch)
          ];
        });
      */

      qemu = {
        package = yttriumQemu;

        verbatimConfig = ''
          cgroup_device_acl = [
            "/dev/null", "/dev/full", "/dev/zero",
            "/dev/random", "/dev/urandom",
            "/dev/ptmx", "/dev/kvm",
            "/dev/kvmfr0"
          ]
        '';

        swtpm.enable = true;

        vhostUserPackages = [ pkgs.virtiofsd ];
      };
    };

    spiceUSBRedirection.enable = true;
  };

  environment.systemPackages = with pkgs; [ passt ];
}
