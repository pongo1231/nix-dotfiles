{
  zfs,
  fetchFromGitHub,
  configFile,
  kernel ? null,
  removeLinuxDRM ? true,
}:

(zfs.override {
  inherit configFile kernel removeLinuxDRM;
}).overrideAttrs
  (
    final: prev:
    let
      rev = "767f518aa50b0499b0f0560cbbe03194620f8556";
    in
    {
      name = builtins.replaceStrings [ prev.version ] [ final.version ] prev.name;
      version = "git-${builtins.substring 0 6 rev}";

      src = fetchFromGitHub {
        owner = "openzfs";
        repo = "zfs";
        inherit rev;
        hash = "sha256-IKlDsx4loftXPauVj3tX5QFguRgq80g8dlrOfojAylE=";
      };

      meta = prev.meta // {
        broken = false;
      };
    }
  )
