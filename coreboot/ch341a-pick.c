/*
 * Choose between several CH341A programmers by USB port (macOS).
 *
 * CH341As have no serial number and flashrom opens the first one it finds. Built as a dylib and
 * loaded with DYLD_INSERT_LIBRARIES, this makes flashrom open the one at $CH341A_LOC instead.
 * Built with -DLIST it is a program that prints the location of every CH341A, one per line.
 * Used by flash_both.sh.
 */
#include <libusb.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define VID 0x1a86
#define PID 0x5512

/* "bus-port.port...": stable for as long as the programmer stays in the same socket */
static void location(libusb_device *dev, char *buf, size_t len)
{
	uint8_t ports[8];
	int n = libusb_get_port_numbers(dev, ports, sizeof(ports));
	int used = snprintf(buf, len, "%d-", libusb_get_bus_number(dev));

	for (int i = 0; i < n && used < (int)len; i++)
		used += snprintf(buf + used, len - used, i ? ".%d" : "%d", ports[i]);
}

static int is_ch341a(libusb_device *dev)
{
	struct libusb_device_descriptor d;

	return !libusb_get_device_descriptor(dev, &d) && d.idVendor == VID && d.idProduct == PID;
}

#ifdef LIST
int main(void)
{
	libusb_device **list;
	char loc[64];

	if (libusb_init(NULL))
		return 1;
	ssize_t n = libusb_get_device_list(NULL, &list);
	for (ssize_t i = 0; i < n; i++) {
		if (!is_ch341a(list[i]))
			continue;
		location(list[i], loc, sizeof(loc));
		puts(loc);
	}
	return n < 0;
}
#else
static libusb_device_handle *pick(libusb_context *ctx, uint16_t vid, uint16_t pid)
{
	const char *want = getenv("CH341A_LOC");
	libusb_device_handle *h = NULL;
	libusb_device **list;
	char loc[64];

	if (!want || vid != VID || pid != PID)
		return libusb_open_device_with_vid_pid(ctx, vid, pid);

	ssize_t n = libusb_get_device_list(ctx, &list);
	for (ssize_t i = 0; i < n && !h; i++) {
		if (!is_ch341a(list[i]))
			continue;
		location(list[i], loc, sizeof(loc));
		if (!strcmp(loc, want) && libusb_open(list[i], &h))
			h = NULL;
	}
	if (n >= 0)
		libusb_free_device_list(list, 1);
	/* Never fall back to another programmer: it may be at the wrong voltage */
	fprintf(stderr, "ch341a-pick: %s %s\n", want, h ? "opened" : "not found");
	return h;
}

__attribute__((used, section("__DATA,__interpose")))
static const struct { const void *new, *old; } interpose[] = {
	{ (const void *)pick, (const void *)libusb_open_device_with_vid_pid },
};
#endif
