// SPDX-License-Identifier: GPL-2.0
/*
 * Backlight for the Facebook FBG-1701 ("Gizmo").
 *
 * The panel's brightness is set by the board's FPGA ("CPLD", LPC I/O 0x280-0x2BF):
 * register 9 (port 0x289) holds the level, 0-255. The i915 PWM ("intel_backlight")
 * isn't wired to the panel on this board. This is the same register Facebook's own
 * gizmo-backlight driver used; found in their OS image, see docs/hardware.md.
 *
 * Exposes /sys/class/backlight/gizmo_backlight. Loads only when the FPGA's signature
 * (0xFA 0xCE at 0x280/0x281) is present, and starts at the level already set, so
 * loading it never changes the screen.
 */
#include <linux/backlight.h>
#include <linux/err.h>
#include <linux/io.h>
#include <linux/ioport.h>
#include <linux/module.h>
#include <linux/platform_device.h>

#define CPLD_BASE		0x280
#define CPLD_SIG0		0x00	/* reads 0xFA */
#define CPLD_SIG1		0x01	/* reads 0xCE */
#define CPLD_BACKLIGHT		0x09	/* brightness 0-255 */
#define GIZMO_MAX_BRIGHTNESS	255

static struct platform_device *gizmo_bl_pdev;

static int gizmo_bl_update_status(struct backlight_device *bl)
{
	outb(backlight_get_brightness(bl), CPLD_BASE + CPLD_BACKLIGHT);
	return 0;
}

static int gizmo_bl_get_brightness(struct backlight_device *bl)
{
	return inb(CPLD_BASE + CPLD_BACKLIGHT);
}

static const struct backlight_ops gizmo_bl_ops = {
	.options	= BL_CORE_SUSPENDRESUME,
	.update_status	= gizmo_bl_update_status,
	.get_brightness	= gizmo_bl_get_brightness,
};

static int gizmo_bl_probe(struct platform_device *pdev)
{
	struct backlight_properties props = {
		.type		= BACKLIGHT_PLATFORM,
		.max_brightness	= GIZMO_MAX_BRIGHTNESS,
		.brightness	= inb(CPLD_BASE + CPLD_BACKLIGHT),
	};
	struct backlight_device *bl;

	bl = devm_backlight_device_register(&pdev->dev, "gizmo_backlight", &pdev->dev,
					    NULL, &gizmo_bl_ops, &props);
	if (IS_ERR(bl))
		return dev_err_probe(&pdev->dev, PTR_ERR(bl), "failed to register backlight\n");

	platform_set_drvdata(pdev, bl);
	dev_info(&pdev->dev, "FPGA backlight at port 0x%x, level %d/%d\n",
		 CPLD_BASE + CPLD_BACKLIGHT, props.brightness, GIZMO_MAX_BRIGHTNESS);
	return 0;
}

static struct platform_driver gizmo_bl_driver = {
	.driver	= { .name = "gizmo-backlight" },
	.probe	= gizmo_bl_probe,
};

static int __init gizmo_bl_init(void)
{
	int ret;

	/* Only the backlight register is claimed; the rest of the FPGA's ports stay free. */
	if (!request_region(CPLD_BASE + CPLD_BACKLIGHT, 1, "gizmo-backlight"))
		return -EBUSY;

	if (inb(CPLD_BASE + CPLD_SIG0) != 0xfa || inb(CPLD_BASE + CPLD_SIG1) != 0xce) {
		pr_info("gizmo-backlight: no Gizmo FPGA at 0x%x\n", CPLD_BASE);
		release_region(CPLD_BASE + CPLD_BACKLIGHT, 1);
		return -ENODEV;
	}

	ret = platform_driver_register(&gizmo_bl_driver);
	if (ret)
		goto err_region;

	gizmo_bl_pdev = platform_device_register_simple("gizmo-backlight", PLATFORM_DEVID_NONE,
							NULL, 0);
	if (IS_ERR(gizmo_bl_pdev)) {
		ret = PTR_ERR(gizmo_bl_pdev);
		goto err_driver;
	}
	return 0;

err_driver:
	platform_driver_unregister(&gizmo_bl_driver);
err_region:
	release_region(CPLD_BASE + CPLD_BACKLIGHT, 1);
	return ret;
}

static void __exit gizmo_bl_exit(void)
{
	platform_device_unregister(gizmo_bl_pdev);
	platform_driver_unregister(&gizmo_bl_driver);
	release_region(CPLD_BASE + CPLD_BACKLIGHT, 1);
}

module_init(gizmo_bl_init);
module_exit(gizmo_bl_exit);

MODULE_DESCRIPTION("FPGA backlight for the Facebook FBG-1701 (Gizmo)");
MODULE_LICENSE("GPL");
