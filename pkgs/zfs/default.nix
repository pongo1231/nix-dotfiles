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
      rev = "a1f4465b17fad34fdad9bb125ab186cb25f76501";
    in
    {
      name = builtins.replaceStrings [ prev.version ] [ final.version ] prev.name;
      version = "git-${builtins.substring 0 6 rev}";

      src = fetchFromGitHub {
        owner = "openzfs";
        repo = "zfs";
        inherit rev;
        hash = "sha256-o8BO3YgspPxO3ygSnd+sHzYeqc1JI/1Z64vef7h0ols=";
      };

      meta = prev.meta // {
        broken = false;
      };
    }
  )
