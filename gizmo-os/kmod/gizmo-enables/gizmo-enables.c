// SPDX-License-Identifier: GPL-2.0
/*
 * Power/enable lines in the FPGA ("CPLD") of the Facebook FBG-1701 ("Gizmo").
 *
 * CPLD register 6 (I/O port 0x286) holds eight enable outputs, one per bit. Names follow
 * Facebook's gizmo-gpio-enables driver (table for CPLD signature 0xFACE):
 *   0 hdmi_en  1 nfc_en  2 backlight_en  3 bt_ant_hi_pwr_en
 *   4 usb_a_en  5 usb_b_en  6 usb_b_hi_power_en  7 usb_a_hi_power_en
 * All read 1 (on) after power-up. Offered as gpiochip "gizmo-enables" so drivers (nxp-nci's
 * enable GPIO) and user space (libgpiod, e.g. the agent's switches) can use them by name.
 *
 * Loading changes nothing. hdmi_en and backlight_en can't be requested unless
 * allow_display_lines=1 — switching them off darkens the panel or the HDMI output; brightness
 * belongs to gizmo-backlight.
 */
#include <linux/bitops.h>
#include <linux/gpio/driver.h>
#include <linux/io.h>
#include <linux/ioport.h>
#include <linux/module.h>
#include <linux/platform_device.h>
#include <linux/spinlock.h>

#define CPLD_BASE	0x280
#define CPLD_SIG0	0x00
#define CPLD_SIG1	0x01
#define CPLD_ENABLES	0x06
#define EN_LINES	8
#define EN_PROTECTED	(BIT(0) | BIT(2))	/* hdmi_en, backlight_en */

static bool allow_display_lines;
module_param(allow_display_lines, bool, 0444);
MODULE_PARM_DESC(allow_display_lines, "Allow requesting hdmi_en and backlight_en (default: no)");

static const char *const gizmo_en_names[EN_LINES] = {
	"hdmi_en", "nfc_en", "backlight_en", "bt_ant_hi_pwr_en",
	"usb_a_en", "usb_b_en", "usb_b_hi_power_en", "usb_a_hi_power_en",
};

struct gizmo_en {
	struct gpio_chip gc;
	spinlock_t lock;
};

static struct platform_device *gizmo_en_pdev;

static int gizmo_en_request(struct gpio_chip *gc, unsigned int offset)
{
	if ((EN_PROTECTED & BIT(offset)) && !allow_display_lines)
		return -EPERM;
	return 0;
}

static int gizmo_en_get(struct gpio_chip *gc, unsigned int offset)
{
	return !!(inb(CPLD_BASE + CPLD_ENABLES) & BIT(offset));
}

static int gizmo_en_set(struct gpio_chip *gc, unsigned int offset, int value)
{
	struct gizmo_en *ge = gpiochip_get_data(gc);
	unsigned long flags;
	u8 v;

	spin_lock_irqsave(&ge->lock, flags);
	v = inb(CPLD_BASE + CPLD_ENABLES);
	v = value ? v | BIT(offset) : v & ~BIT(offset);
	outb(v, CPLD_BASE + CPLD_ENABLES);
	spin_unlock_irqrestore(&ge->lock, flags);
	return 0;
}

static int gizmo_en_get_direction(struct gpio_chip *gc, unsigned int offset)
{
	return GPIO_LINE_DIRECTION_OUT;
}

static int gizmo_en_direction_input(struct gpio_chip *gc, unsigned int offset)
{
	return -EINVAL;	/* outputs only */
}

static int gizmo_en_direction_output(struct gpio_chip *gc, unsigned int offset, int value)
{
	return gizmo_en_set(gc, offset, value);
}

static int gizmo_en_probe(struct platform_device *pdev)
{
	struct gizmo_en *ge;
	int ret;

	ge = devm_kzalloc(&pdev->dev, sizeof(*ge), GFP_KERNEL);
	if (!ge)
		return -ENOMEM;
	spin_lock_init(&ge->lock);

	ge->gc.label		= "gizmo-enables";
	ge->gc.parent		= &pdev->dev;
	ge->gc.owner		= THIS_MODULE;
	ge->gc.base		= -1;
	ge->gc.ngpio		= EN_LINES;
	ge->gc.names		= gizmo_en_names;
	ge->gc.can_sleep	= false;
	ge->gc.request		= gizmo_en_request;
	ge->gc.get		= gizmo_en_get;
	ge->gc.set		= gizmo_en_set;
	ge->gc.get_direction	= gizmo_en_get_direction;
	ge->gc.direction_input	= gizmo_en_direction_input;
	ge->gc.direction_output	= gizmo_en_direction_output;

	ret = devm_gpiochip_add_data(&pdev->dev, &ge->gc, ge);
	if (ret)
		return dev_err_probe(&pdev->dev, ret, "failed to add gpiochip\n");

	dev_info(&pdev->dev, "%d enable lines, now 0x%02x%s\n", EN_LINES,
		 inb(CPLD_BASE + CPLD_ENABLES),
		 allow_display_lines ? "" : " (hdmi_en, backlight_en protected)");
	return 0;
}

static struct platform_driver gizmo_en_driver = {
	.driver	= { .name = "gizmo-enables" },
	.probe	= gizmo_en_probe,
};

static int __init gizmo_en_init(void)
{
	int ret;

	if (!request_region(CPLD_BASE + CPLD_ENABLES, 1, "gizmo-enables"))
		return -EBUSY;

	if (inb(CPLD_BASE + CPLD_SIG0) != 0xfa || inb(CPLD_BASE + CPLD_SIG1) != 0xce) {
		pr_info("gizmo-enables: no Gizmo FPGA at 0x%x\n", CPLD_BASE);
		ret = -ENODEV;
		goto err_region;
	}

	ret = platform_driver_register(&gizmo_en_driver);
	if (ret)
		goto err_region;

	gizmo_en_pdev = platform_device_register_simple("gizmo-enables", PLATFORM_DEVID_NONE,
							NULL, 0);
	if (IS_ERR(gizmo_en_pdev)) {
		ret = PTR_ERR(gizmo_en_pdev);
		goto err_driver;
	}
	return 0;

err_driver:
	platform_driver_unregister(&gizmo_en_driver);
err_region:
	release_region(CPLD_BASE + CPLD_ENABLES, 1);
	return ret;
}

static void __exit gizmo_en_exit(void)
{
	platform_device_unregister(gizmo_en_pdev);
	platform_driver_unregister(&gizmo_en_driver);
	release_region(CPLD_BASE + CPLD_ENABLES, 1);
}

module_init(gizmo_en_init);
module_exit(gizmo_en_exit);

MODULE_DESCRIPTION("FPGA enable lines of the Facebook FBG-1701 (Gizmo)");
MODULE_LICENSE("GPL");
