// SPDX-License-Identifier: GPL-2.0
/*
 * RGB light zones of the Facebook FBG-1701 ("Gizmo").
 *
 * Each side of the unit has four light zones, top to bottom in the tabletop orientation,
 * each lit by one TI LP55231 (9 outputs) at 0x32..0x35 behind a PCA9543 mux at SMBus 0x72
 * (channel 0 = left, channel 1 = right). Outputs D1-D3 are blue, D4-D6 green, D7-D9 red;
 * the three outputs of a colour are driven together.
 *
 * Every zone is a multicolour LED, gizmo:rgb:<side>-<zone>: brightness 0-255 and
 * multi_intensity "red green blue". Probe adopts the chips' current colour as the zone's
 * intensities (white after power-up) and, with default_off (the default), switches the zone
 * off; writing a brightness brings that colour back. default_off=0 leaves the LEDs as found.
 *
 * Instantiated by the gizmo-leds service on the mux's child buses, as "gizmo-led-left"
 * or "gizmo-led-right" at 0x32..0x35 (see gizmo-leds.initd).
 */
#include <linux/i2c.h>
#include <linux/led-class-multicolor.h>
#include <linux/module.h>
#include <linux/mutex.h>

static bool default_off = true;
module_param(default_off, bool, 0444);
MODULE_PARM_DESC(default_off, "Switch the light zones off when the driver loads (default: yes)");

#define LP_ENABLE		0x00	/* bit 6: chip enable */
#define LP_OUTPUT_ON_MSB	0x04	/* bit 0: D9 */
#define LP_OUTPUT_ON_LSB	0x05	/* bits 0-7: D1-D8 */
#define LP_PWM(n)		(0x16 + (n))	/* n = 0..8 for D1..D9 */
#define LP_MISC			0x36
#define LP_CHIP_EN		BIT(6)

enum { GZ_BLUE, GZ_GREEN, GZ_RED, GZ_COLOURS };
/* First output (0-based) of each colour's group of three. */
static const u8 gz_first_output[GZ_COLOURS] = { [GZ_BLUE] = 0, [GZ_GREEN] = 3, [GZ_RED] = 6 };

enum { GZ_LEFT, GZ_RIGHT };

struct gizmo_led {
	struct i2c_client *client;
	struct led_classdev_mc mc;
	struct mc_subled subled[GZ_COLOURS];
	struct mutex lock;
	char name[32];
};

static int gz_write_colour(struct gizmo_led *gl, int colour, u8 level)
{
	int i, ret;

	for (i = 0; i < 3; i++) {
		ret = i2c_smbus_write_byte_data(gl->client,
						LP_PWM(gz_first_output[colour] + i), level);
		if (ret)
			return ret;
	}
	return 0;
}

static int gz_brightness_set(struct led_classdev *cdev, enum led_brightness brightness)
{
	struct led_classdev_mc *mc = lcdev_to_mccdev(cdev);
	struct gizmo_led *gl = container_of(mc, struct gizmo_led, mc);
	int c, ret = 0;

	led_mc_calc_color_components(mc, brightness);
	mutex_lock(&gl->lock);
	for (c = 0; c < GZ_COLOURS && !ret; c++)
		ret = gz_write_colour(gl, gl->subled[c].channel, gl->subled[c].brightness);
	mutex_unlock(&gl->lock);
	return ret;
}

static int gz_probe(struct i2c_client *client)
{
	const struct i2c_device_id *id = i2c_client_get_device_id(client);
	struct device *dev = &client->dev;
	static const int colour_id[GZ_COLOURS] = {
		[GZ_RED] = LED_COLOR_ID_RED, [GZ_GREEN] = LED_COLOR_ID_GREEN,
		[GZ_BLUE] = LED_COLOR_ID_BLUE,
	};
	/* multi_intensity order is red, green, blue */
	static const int order[GZ_COLOURS] = { GZ_RED, GZ_GREEN, GZ_BLUE };
	struct gizmo_led *gl;
	int i, en, level, max = 0, ret;

	if (client->addr < 0x32 || client->addr > 0x35)
		return -ENODEV;

	en = i2c_smbus_read_byte_data(client, LP_ENABLE);
	if (en < 0)
		return dev_err_probe(dev, en, "no LP55231 at 0x%02x\n", client->addr);

	gl = devm_kzalloc(dev, sizeof(*gl), GFP_KERNEL);
	if (!gl)
		return -ENOMEM;
	gl->client = client;
	mutex_init(&gl->lock);

	/* Make sure the chip runs and all nine outputs are switched on; levels stay as they are. */
	if (!(en & LP_CHIP_EN)) {
		ret = i2c_smbus_write_byte_data(client, LP_ENABLE, en | LP_CHIP_EN);
		if (ret)
			return ret;
	}
	ret = i2c_smbus_write_byte_data(client, LP_OUTPUT_ON_MSB, 0x01) ?:
	      i2c_smbus_write_byte_data(client, LP_OUTPUT_ON_LSB, 0xff);
	if (ret)
		return ret;

	for (i = 0; i < GZ_COLOURS; i++) {
		int c = order[i];

		level = i2c_smbus_read_byte_data(client, LP_PWM(gz_first_output[c]));
		if (level < 0)
			return level;
		gl->subled[i].color_index = colour_id[c];
		gl->subled[i].channel = c;
		gl->subled[i].intensity = level;
		max = max(max, level);
	}
	/* Off already (warm reboot after default_off): use the power-up white as the colour. */
	if (!max) {
		gl->subled[0].intensity = 240;	/* red */
		gl->subled[1].intensity = 190;	/* green */
		gl->subled[2].intensity = 160;	/* blue */
	}

	gl->mc.subled_info = gl->subled;
	gl->mc.num_colors = GZ_COLOURS;
	gl->mc.led_cdev.max_brightness = 255;
	gl->mc.led_cdev.brightness = max ? 255 : 0;
	if (default_off) {
		for (i = 0; i < 9; i++) {
			ret = i2c_smbus_write_byte_data(client, LP_PWM(i), 0);
			if (ret)
				return ret;
		}
		gl->mc.led_cdev.brightness = 0;
	}
	gl->mc.led_cdev.brightness_set_blocking = gz_brightness_set;
	snprintf(gl->name, sizeof(gl->name), "gizmo:rgb:%s-%d",
		 id->driver_data == GZ_LEFT ? "left" : "right", client->addr - 0x31);
	gl->mc.led_cdev.name = gl->name;

	ret = devm_led_classdev_multicolor_register(dev, &gl->mc);
	if (ret)
		return dev_err_probe(dev, ret, "failed to register %s\n", gl->name);

	i2c_set_clientdata(client, gl);
	dev_info(dev, "%s: red %d green %d blue %d\n", gl->name,
		 gl->subled[0].intensity, gl->subled[1].intensity, gl->subled[2].intensity);
	return 0;
}

static const struct i2c_device_id gz_ids[] = {
	{ "gizmo-led-left", GZ_LEFT },
	{ "gizmo-led-right", GZ_RIGHT },
	{ }
};
MODULE_DEVICE_TABLE(i2c, gz_ids);

static struct i2c_driver gz_driver = {
	.driver		= { .name = "gizmo-leds" },
	.probe		= gz_probe,
	.id_table	= gz_ids,
};
module_i2c_driver(gz_driver);

MODULE_DESCRIPTION("RGB light zones (LP55231) of the Facebook FBG-1701 (Gizmo)");
MODULE_LICENSE("GPL");
