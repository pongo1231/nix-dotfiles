{
  lib,
  buildGoModule,
  fetchFromGitHub,
  installShellFiles,
  patch,
}:
buildGoModule (finalAttrs: {
  pname = "distrobox";
  version = "2.0.0-rc.4-unstable-2026-09-17";

  src = fetchFromGitHub {
    owner = "89luca89";
    repo = "distrobox";
    rev = "aace0cb034782bfd8490953c2ac4caf95485fb33";
    hash = "sha256-ownGcYV+99T9pMokYX2otDg+9/b0fFVie+aRGbHqVZw=";
  };

  vendorHash = "sha256-ZojKkOJiEiRWby1oTIh7pxvgGXHtkORDsFGCyIoYB7M=";

  patches = [
    (patch /distrobox/fix-gnome-app-matching.patch)
  ];

  ldflags = [
    "-X github.com/89luca89/distrobox/pkg/version.Version=${finalAttrs.version}"
  ];

  nativeBuildInputs = [ installShellFiles ];

  doCheck = false;

  postInstall = ''
    for sub in assemble create enter ephemeral generate-entry ls list rm stop upgrade; do
      ln -s distrobox $out/bin/distrobox-$sub
    done

    install -Dm755 internal/inside-distrobox/assets/distrobox-{init,export,host-exec} -t $out/bin

    installManPage man/man1/*.1
    installShellCompletion --bash completions/bash/distrobox --zsh completions/zsh/_distrobox

    install -Dm644 icons/terminal-distrobox-icon.svg \
      $out/share/icons/hicolor/scalable/apps/terminal-distrobox-icon.svg
    for size in 16 22 24 32 36 48 64 72 96 128 256; do
      install -Dm644 icons/hicolor/''${size}x''${size}/apps/terminal-distrobox-icon.png \
        $out/share/icons/hicolor/''${size}x''${size}/apps/terminal-distrobox-icon.png
    done
  '';

  meta = {
    description = "Wrapper around podman or docker to create and start containers";
    homepage = "https://distrobox.it/";
    license = lib.licenses.gpl3Only;
    mainProgram = "distrobox";
    platforms = lib.platforms.linux;
  };
})
