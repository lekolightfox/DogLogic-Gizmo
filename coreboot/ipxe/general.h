/* Gizmo (FBG-1701): no Ctrl-B prompt while SeaBIOS is still in POST.
 * Booting from that shell starts Linux before SeaBIOS finalises its memory
 * map and the kernel hangs. The prompt at boot time (BANNER_TIMEOUT) stays. */
#undef ROM_BANNER_TIMEOUT
#define ROM_BANNER_TIMEOUT 0
