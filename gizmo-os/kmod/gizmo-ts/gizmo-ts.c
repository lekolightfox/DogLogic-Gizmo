// SPDX-License-Identifier: GPL-2.0
/*
 * Touchscreen of the Facebook FBG-1701 ("Gizmo") for the kernel's edt-ft5x06 driver.
 *
 * The FocalTech FT7511 (chip ID 0x54, panel ID 0x88) sits at SMBus 0x38 with its
 * interrupt on gizmo-intc line 0 ("touchpanel_intr", active low, one pulse per report).
 * x86 has no device tree to describe that, so this module creates the I2C device with
 * the interrupt and the panel's native size attached; edt-ft5x06 binds to it in its
 * generic FocalTech mode, as "edt-ft5506" (10 touch points).
 *
 * Needs gizmo-intc. Replaces the user-space poller ft5x-uinput: stop that first, the two
 * must not drive the chip at the same time. Unloading removes the device again.
 */
#include <linux/gpio/consumer.h>
#include <linux/gpio/driver.h>
#include <linux/i2c.h>
#include <linux/irq.h>
#include <linux/module.h>
#include <linux/property.h>

#define TOUCH_ADDR	0x38
#define TOUCH_LINE	0	/* gizmo-intc "touchpanel_intr" */

static const struct property_entry gizmo_ts_props[] = {
	PROPERTY_ENTRY_U32("touchscreen-size-x", 1200),
	PROPERTY_ENTRY_U32("touchscreen-size-y", 1920),
	{ }
};

static const struct software_node gizmo_ts_swnode = {
	.name = "gizmo-ts",
	.properties = gizmo_ts_props,
};

static struct i2c_client *gizmo_ts_client;

static int match_i801(struct device *dev, const void *data)
{
	struct i2c_adapter *adap = i2c_verify_adapter(dev);

	return adap && !strncmp(adap->name, "SMBus I801", 10);
}

static int __init gizmo_ts_init(void)
{
	struct i2c_board_info info = {
		I2C_BOARD_INFO("edt-ft5506", TOUCH_ADDR),
		.swnode = &gizmo_ts_swnode,
	};
	struct gpio_device *gdev;
	struct i2c_adapter *adap;
	struct device *dev;
	int irq;

	gdev = gpio_device_find_by_label("gizmo-intc");
	if (!gdev) {
		pr_err("gizmo-ts: gizmo-intc not loaded\n");
		return -ENODEV;
	}
	irq = gpiod_to_irq(gpio_device_get_desc(gdev, TOUCH_LINE));
	gpio_device_put(gdev);
	if (irq < 0)
		return irq;
	irq_set_irq_type(irq, IRQ_TYPE_EDGE_FALLING);
	info.irq = irq;

	dev = bus_find_device(&i2c_bus_type, NULL, NULL, match_i801);
	if (!dev) {
		pr_err("gizmo-ts: no i801 SMBus\n");
		return -ENODEV;
	}
	adap = i2c_verify_adapter(dev);

	gizmo_ts_client = i2c_new_client_device(adap, &info);
	put_device(dev);
	if (IS_ERR(gizmo_ts_client))
		return PTR_ERR(gizmo_ts_client);

	pr_info("gizmo-ts: edt-ft5506 at %s-%04x, IRQ %d\n", adap->name, TOUCH_ADDR, irq);
	return 0;
}

static void __exit gizmo_ts_exit(void)
{
	i2c_unregister_device(gizmo_ts_client);
}

module_init(gizmo_ts_init);
module_exit(gizmo_ts_exit);

MODULE_DESCRIPTION("FBG-1701 (Gizmo) touchscreen device for edt-ft5x06");
MODULE_LICENSE("GPL");
MODULE_SOFTDEP("pre: gizmo-intc edt-ft5x06");
