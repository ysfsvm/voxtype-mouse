pkgname=voxtype-mouse
pkgver=1.9.0
pkgrel=1
pkgdesc="Mouse buttons as push-to-talk for Voxtype, only in chosen windows (KDE Plasma 6, Hyprland, Sway)"
arch=('any')
license=('MIT')
depends=('python' 'python-evdev' 'python-dbus' 'python-gobject')
optdepends=('voxtype: the dictation daemon this controls (must provide /usr/bin/voxtype)')
install=voxtype-mouse.install
source=(voxtype-mouse.py kwin.js config.toml voxtype-mouse.service 70-voxtype-mouse.rules test.py LICENSE)
sha256sums=(SKIP SKIP SKIP SKIP SKIP SKIP SKIP)

check() {
    dbus-run-session python3 test.py voxtype-mouse.py
}

package() {
    install -Dm755 voxtype-mouse.py "$pkgdir/usr/bin/voxtype-mouse"
    install -Dm644 kwin.js config.toml -t "$pkgdir/usr/share/voxtype-mouse"
    install -Dm644 voxtype-mouse.service -t "$pkgdir/usr/lib/systemd/user"
    install -Dm644 70-voxtype-mouse.rules -t "$pkgdir/usr/lib/udev/rules.d"
    install -Dm644 LICENSE -t "$pkgdir/usr/share/licenses/$pkgname"
}
