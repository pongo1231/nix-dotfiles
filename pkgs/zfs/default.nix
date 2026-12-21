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
      rev = "879cb38655bcb2fa662a0f4b3b0fcde66bcc05dd";
    in
    {
      name = builtins.replaceStrings [ prev.version ] [ final.version ] prev.name;
      version = "git-${builtins.substring 0 6 rev}";

      src = fetchFromGitHub {
        owner = "openzfs";
        repo = "zfs";
        inherit rev;
        hash = "sha256-PrXr6aH6Np9K7FQr36FfyCExUNbH310wijZxUKrKYTk=";
      };

      meta = prev.meta // {
        broken = false;
      };
    }
  )
