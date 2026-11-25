// SPDX-License-Identifier: MIT
/*
 * ft5x-uinput: polled touchscreen driver for the Facebook FBG-1701 (Gizmo).
 *
 * The FocalTech controller sits on the i801 SMBus at 0x38 with no interrupt line
 * wired to the SoC, so the kernel's edt-ft5x06 driver can't be used. This polls the
 * touch registers over /dev/i2c-N and republishes them through uinput as a standard
 * multitouch (type B) touchscreen.
 *
 * Coordinates are reported in the panel's native portrait space (1200x1920).
 * Rotation is left to the application (Custom App rotates its UI inside a native window).
 *
 * Usage: ft5x-uinput [-b bus] [-a addr] [-r hz (default 100)] [-v]
 */
#include <errno.h>
#include <fcntl.h>
#include <linux/i2c-dev.h>
#include <linux/i2c.h>
#include <linux/input.h>
#include <linux/uinput.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <time.h>
#include <unistd.h>

#define PANEL_W 1200
#define PANEL_H 1920
#define MAX_POINTS 5          /* 31-byte block read covers TD_STATUS + 5 points */
#define REG_TD_STATUS 0x02
#define POINT_BYTES 6
#define REG_CTRL 0x86        /* 1 = auto-switch to slow monitor scan when idle */
#define REG_POWER_MODE 0xa5  /* 0 = active, 1 = monitor */
#define KEEPALIVE_SECONDS 30
#define STATS_SECONDS 10

static volatile sig_atomic_t running = 1;
static int verbose;

static void on_signal(int sig)
{
	(void)sig;
	running = 0;
}

static int i2c_block_read(int fd, uint8_t reg, uint8_t *buf, uint8_t len)
{
	union i2c_smbus_data data;
	struct i2c_smbus_ioctl_data args = {
		.read_write = I2C_SMBUS_READ,
		.command = reg,
		.size = I2C_SMBUS_I2C_BLOCK_DATA,
		.data = &data,
	};
	data.block[0] = len;
	if (ioctl(fd, I2C_SMBUS, &args) < 0)
		return -1;
	memcpy(buf, &data.block[1], len);
	return data.block[0];
}

static int i2c_byte_access(int fd, char rw, uint8_t reg, uint8_t *val)
{
	union i2c_smbus_data data = { .byte = *val };
	struct i2c_smbus_ioctl_data args = {
		.read_write = rw,
		.command = reg,
		.size = I2C_SMBUS_BYTE_DATA,
		.data = &data,
	};
	if (ioctl(fd, I2C_SMBUS, &args) < 0)
		return -1;
	*val = data.byte;
	return 0;
}

/*
 * The controller drops into a slow "monitor" scan after a few idle seconds, which
 * makes the first touch after a pause feel laggy. Keep it in active mode.
 */
static void keep_active(int fd)
{
	uint8_t v = 0;
	if (i2c_byte_access(fd, I2C_SMBUS_READ, REG_CTRL, &v) == 0 && v != 0) {
		v = 0;
		i2c_byte_access(fd, I2C_SMBUS_WRITE, REG_CTRL, &v);
		if (verbose)
			fprintf(stderr, "ft5x-uinput: disabled auto monitor mode\n");
	}
	if (i2c_byte_access(fd, I2C_SMBUS_READ, REG_POWER_MODE, &v) == 0 && v != 0) {
		v = 0;
		i2c_byte_access(fd, I2C_SMBUS_WRITE, REG_POWER_MODE, &v);
		if (verbose)
			fprintf(stderr, "ft5x-uinput: switched controller to active mode\n");
	}
}

static void emit(int fd, int type, int code, int value)
{
	struct input_event ev = { .type = type, .code = code, .value = value };
	if (write(fd, &ev, sizeof(ev)) < 0 && verbose)
		perror("uinput write");
}

static void abs_setup(int fd, int code, int max)
{
	struct uinput_abs_setup a = { .code = code };
	a.absinfo.minimum = 0;
	a.absinfo.maximum = max;
	ioctl(fd, UI_ABS_SETUP, &a);
}

static int uinput_open(void)
{
	int fd = open("/dev/uinput", O_WRONLY | O_NONBLOCK);
	if (fd < 0)
		return -1;

	ioctl(fd, UI_SET_EVBIT, EV_KEY);
	ioctl(fd, UI_SET_KEYBIT, BTN_TOUCH);
	ioctl(fd, UI_SET_EVBIT, EV_ABS);
	ioctl(fd, UI_SET_ABSBIT, ABS_X);
	ioctl(fd, UI_SET_ABSBIT, ABS_Y);
	ioctl(fd, UI_SET_ABSBIT, ABS_MT_SLOT);
	ioctl(fd, UI_SET_ABSBIT, ABS_MT_TRACKING_ID);
	ioctl(fd, UI_SET_ABSBIT, ABS_MT_POSITION_X);
	ioctl(fd, UI_SET_ABSBIT, ABS_MT_POSITION_Y);
	ioctl(fd, UI_SET_PROPBIT, INPUT_PROP_DIRECT);

	abs_setup(fd, ABS_X, PANEL_W - 1);
	abs_setup(fd, ABS_Y, PANEL_H - 1);
	abs_setup(fd, ABS_MT_POSITION_X, PANEL_W - 1);
	abs_setup(fd, ABS_MT_POSITION_Y, PANEL_H - 1);
	abs_setup(fd, ABS_MT_SLOT, MAX_POINTS - 1);
	abs_setup(fd, ABS_MT_TRACKING_ID, 65535);

	struct uinput_setup setup = { 0 };
	setup.id.bustype = BUS_I2C;
	setup.id.vendor = 0x2808;   /* FocalTech */
	setup.id.product = 0x0054;  /* chip id 0x54 */
	snprintf(setup.name, sizeof(setup.name), "FocalTech FT5x Gizmo Touchscreen");
	if (ioctl(fd, UI_DEV_SETUP, &setup) < 0 || ioctl(fd, UI_DEV_CREATE) < 0) {
		close(fd);
		return -1;
	}
	return fd;
}

int main(int argc, char **argv)
{
	int bus = 0, addr = 0x38, hz = 100, opt;
	while ((opt = getopt(argc, argv, "b:a:r:v")) != -1) {
		switch (opt) {
		case 'b': bus = atoi(optarg); break;
		case 'a': addr = (int)strtol(optarg, NULL, 0); break;
		case 'r': hz = atoi(optarg); break;
		case 'v': verbose = 1; break;
		default:
			fprintf(stderr, "usage: %s [-b bus] [-a addr] [-r hz] [-v]\n", argv[0]);
			return 2;
		}
	}
	if (hz < 10 || hz > 200)
		hz = 100;

	char dev[32];
	snprintf(dev, sizeof(dev), "/dev/i2c-%d", bus);
	int i2c = open(dev, O_RDWR);
	if (i2c < 0) {
		perror(dev);
		return 1;
	}
	/* Nothing in the kernel binds 0x38, but force in case something does later. */
	if (ioctl(i2c, I2C_SLAVE_FORCE, addr) < 0) {
		perror("I2C_SLAVE_FORCE");
		return 1;
	}

	int ui = uinput_open();
	if (ui < 0) {
		perror("uinput");
		return 1;
	}

	signal(SIGINT, on_signal);
	signal(SIGTERM, on_signal);

	const long period_ns = 1000000000L / hz;
	int active[MAX_POINTS] = { 0 };    /* tracking id per slot, 0 = free */
	int next_tracking = 1;
	int was_touching = 0, errors = 0;
	uint8_t buf[1 + MAX_POINTS * POINT_BYTES];

	/* Read-time statistics, logged every STATS_SECONDS while touching. */
	long stat_reads = 0, stat_ns = 0, stat_max_ns = 0, stat_overruns = 0;
	struct timespec stat_start, next;
	clock_gettime(CLOCK_MONOTONIC, &stat_start);
	next = stat_start;

	fprintf(stderr, "ft5x-uinput: polling %s addr 0x%02x at %d Hz\n", dev, addr, hz);
	keep_active(i2c);
	long polls = 0;

	while (running) {
		/*
		 * Fixed-rate schedule. The i801 SMBus runs without interrupts on this board
		 * (i2c_i801.disable_features=0x10), so each byte costs a polling sleep in the
		 * kernel; sleeping a full period *after* the read would halve the sample rate.
		 */
		next.tv_nsec += period_ns;
		while (next.tv_nsec >= 1000000000L) {
			next.tv_nsec -= 1000000000L;
			next.tv_sec++;
		}
		struct timespec now;
		clock_gettime(CLOCK_MONOTONIC, &now);
		if (now.tv_sec > next.tv_sec || (now.tv_sec == next.tv_sec && now.tv_nsec > next.tv_nsec)) {
			next = now;  /* overran: don't try to catch up */
			stat_overruns++;
		} else {
			clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &next, NULL);
		}
		if (++polls % ((long)hz * KEEPALIVE_SECONDS) == 0)
			keep_active(i2c);

		/* Status byte + first finger in one short read; more fingers only if present. */
		struct timespec t0, t1;
		clock_gettime(CLOCK_MONOTONIC, &t0);
		if (i2c_block_read(i2c, REG_TD_STATUS, buf, 1 + POINT_BYTES) < 0) {
			if (++errors == 50)
				fprintf(stderr, "ft5x-uinput: repeated read errors: %s\n", strerror(errno));
			continue;
		}
		errors = 0;

		int count = buf[0] & 0x0f;
		if (count > MAX_POINTS)  /* 0xff when idle, or more fingers than we read */
			count = (buf[0] == 0xff) ? 0 : MAX_POINTS;
		if (count > 1 &&
		    i2c_block_read(i2c, REG_TD_STATUS + 1 + POINT_BYTES, &buf[1 + POINT_BYTES],
				   (count - 1) * POINT_BYTES) < 0)
			count = 1;
		clock_gettime(CLOCK_MONOTONIC, &t1);

		if (count > 0) {
			long ns = (t1.tv_sec - t0.tv_sec) * 1000000000L + (t1.tv_nsec - t0.tv_nsec);
			stat_reads++;
			stat_ns += ns;
			if (ns > stat_max_ns)
				stat_max_ns = ns;
		}
		if (t1.tv_sec - stat_start.tv_sec >= STATS_SECONDS) {
			if (stat_reads)
				fprintf(stderr, "ft5x-uinput: %ld touch reads in %lds, avg %.1f ms, max %.1f ms, %ld overruns\n",
					stat_reads, (long)(t1.tv_sec - stat_start.tv_sec),
					stat_ns / 1e6 / stat_reads, stat_max_ns / 1e6, stat_overruns);
			stat_reads = stat_ns = stat_max_ns = stat_overruns = 0;
			stat_start = t1;
		}

		int seen[MAX_POINTS] = { 0 };
		int first_x = -1, first_y = -1;

		for (int i = 0; i < count; i++) {
			const uint8_t *p = &buf[1 + i * POINT_BYTES];
			int event = p[0] >> 6;          /* 0 down, 1 up, 2 contact, 3 none */
			int id = p[2] >> 4;             /* controller's finger id */
			int x = ((p[0] & 0x0f) << 8) | p[1];
			int y = ((p[2] & 0x0f) << 8) | p[3];
			if (id >= MAX_POINTS || event == 1 || event == 3)
				continue;
			if (x >= PANEL_W) x = PANEL_W - 1;
			if (y >= PANEL_H) y = PANEL_H - 1;

			emit(ui, EV_ABS, ABS_MT_SLOT, id);
			if (!active[id]) {
				active[id] = next_tracking++;
				if (next_tracking > 65535)
					next_tracking = 1;
				emit(ui, EV_ABS, ABS_MT_TRACKING_ID, active[id]);
			}
			emit(ui, EV_ABS, ABS_MT_POSITION_X, x);
			emit(ui, EV_ABS, ABS_MT_POSITION_Y, y);
			seen[id] = 1;
			if (first_x < 0) {
				first_x = x;
				first_y = y;
			}
			if (verbose)
				fprintf(stderr, "id %d ev %d x %d y %d\n", id, event, x, y);
		}

		/* Release slots whose finger went away. */
		for (int s = 0; s < MAX_POINTS; s++) {
			if (active[s] && !seen[s]) {
				emit(ui, EV_ABS, ABS_MT_SLOT, s);
				emit(ui, EV_ABS, ABS_MT_TRACKING_ID, -1);
				active[s] = 0;
			}
		}

		int touching = first_x >= 0;
		if (touching) {
			emit(ui, EV_ABS, ABS_X, first_x);
			emit(ui, EV_ABS, ABS_Y, first_y);
		}
		if (touching != was_touching)
			emit(ui, EV_KEY, BTN_TOUCH, touching);
		if (touching || was_touching)
			emit(ui, EV_SYN, SYN_REPORT, 0);
		was_touching = touching;
	}

	ioctl(ui, UI_DEV_DESTROY);
	close(ui);
	close(i2c);
	return 0;
}
