{
  lib,
  stdenv,
  fetchzip,
  glib,
  patch,
}:
stdenv.mkDerivation {
  pname = "gnome-shell-extension-adjust-display-brightness";
  version = "9";

  src = fetchzip {
    url = "https://gitlab.com/bruno.englert/gnome-extension-brightness/-/archive/bbfc7383728cbc19ce15dacaf92c7a0be5eefeff/gnome-extension-brightness-bbfc7383728cbc19ce15dacaf92c7a0be5eefeff.tar.gz";
    hash = "sha256-036i2abxLEsKs2gBb+nAZK8p1SYM4etB1uq7Tks/qEg=";
  };

  patches = [
    (patch /brightness2/local-changes.patch)
  ];

  patchFlags = [
    "-p1"
    "--fuzz=0"
  ];

  nativeBuildInputs = [ glib ];

  buildPhase = ''
    runHook preBuild
    glib-compile-schemas --strict src/schemas
    runHook postBuild
  '';

  installPhase = ''
    runHook preInstall
    dir=$out/share/gnome-shell/extensions/gnome-extension-brightness2@bruno.englert.gitlab.com
    mkdir -p "$dir"
    cp -r src/. "$dir"
    cp LICENSE "$dir"
    runHook postInstall
  '';

  meta = {
    description = "Control external monitor brightness via DDC/CI, with software dimming for displays without backlight control";
    platforms = lib.platforms.linux;
  };

  passthru.extensionUuid = "gnome-extension-brightness2@bruno.englert.gitlab.com";
}
