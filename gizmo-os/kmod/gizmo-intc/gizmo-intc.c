// SPDX-License-Identifier: GPL-2.0
/*
 * Interrupt controller in the FPGA ("CPLD") of the Facebook FBG-1701 ("Gizmo").
 *
 * Eight interrupt lines from the board's chips come into the FPGA (LPC I/O 0x280-0x2BF),
 * which signals the CPU on ISA IRQ 7. This driver offers them as a gpiochip with an
 * irqchip, so kernel drivers can take them as interrupts and user space can wait for edges
 * through /dev/gpiochipN. Line names follow Facebook's gizmo-intc driver (table for CPLD
 * signature 0xFACE).
 *
 * Registers (offsets from 0x280), confirmed on hardware:
 *   0x0A  raw line levels                       (read)
 *   0x0B  trigger: 1 = edge, 0 = level          (per line)
 *   0x0C  polarity: 1 = rising/high, 0 = falling/low
 *   0x0D  write 1 to a line's bit to acknowledge it (reads back the inverted levels, so
 *         never read-modify-write it)
 *   0x0E  enable: 1 = unmasked
 *   0x0F  pending: enabled lines that triggered. Edge: latched until acknowledged.
 *         Level: stays set while the line is asserted.
 * No "both edges" mode.
 */
#include <linux/bitops.h>
#include <linux/gpio/driver.h>
#include <linux/interrupt.h>
#include <linux/io.h>
#include <linux/ioport.h>
#include <linux/irq.h>
#include <linux/irqchip/chained_irq.h>
#include <linux/module.h>
#include <linux/platform_device.h>
#include <linux/spinlock.h>

#define CPLD_BASE	0x280
#define CPLD_SIG0	0x00
#define CPLD_SIG1	0x01
#define INTC_REG_FIRST	0x0a
#define INTC_LEVEL	0x0a
#define INTC_EDGE	0x0b
#define INTC_POLARITY	0x0c
#define INTC_ACK	0x0d
#define INTC_ENABLE	0x0e
#define INTC_PENDING	0x0f
#define INTC_NREGS	6
#define INTC_LINES	8

static int parent_irq = 7;
module_param(parent_irq, int, 0444);
MODULE_PARM_DESC(parent_irq, "CPU interrupt the FPGA signals on (ISA IRQ 7)");

static const char *const gizmo_intc_names[INTC_LINES] = {
	"touchpanel_intr", "nfc_intr", "current_sense_intr", "ambient_light_sensor_intr",
	"audio_codec_intr", "i2c_intr", "edp_intr", "accelerometer_intr",
};

struct gizmo_intc {
	struct gpio_chip gc;
	raw_spinlock_t lock;
};

static struct platform_device *gizmo_intc_pdev;

static u8 rd(unsigned int reg)
{
	return inb(CPLD_BASE + reg);
}

static void wr(unsigned int reg, u8 val)
{
	outb(val, CPLD_BASE + reg);
}

/* Read-modify-write of a configuration register, under the lock. */
static void update_bit(struct gizmo_intc *gi, unsigned int reg, unsigned int bit, bool on)
{
	unsigned long flags;
	u8 v;

	raw_spin_lock_irqsave(&gi->lock, flags);
	v = rd(reg);
	v = on ? v | BIT(bit) : v & ~BIT(bit);
	wr(reg, v);
	raw_spin_unlock_irqrestore(&gi->lock, flags);
}

/* gpiochip: input-only lines, value = raw level */

static int gizmo_intc_get(struct gpio_chip *gc, unsigned int offset)
{
	return !!(rd(INTC_LEVEL) & BIT(offset));
}

static int gizmo_intc_get_direction(struct gpio_chip *gc, unsigned int offset)
{
	return GPIO_LINE_DIRECTION_IN;
}

static int gizmo_intc_direction_input(struct gpio_chip *gc, unsigned int offset)
{
	return 0;
}

/* irqchip */

static void gizmo_intc_mask(struct irq_data *d)
{
	struct gpio_chip *gc = irq_data_get_irq_chip_data(d);
	struct gizmo_intc *gi = gpiochip_get_data(gc);
	irq_hw_number_t hw = irqd_to_hwirq(d);

	update_bit(gi, INTC_ENABLE, hw, false);
	gpiochip_disable_irq(gc, hw);
}

static void gizmo_intc_unmask(struct irq_data *d)
{
	struct gpio_chip *gc = irq_data_get_irq_chip_data(d);
	struct gizmo_intc *gi = gpiochip_get_data(gc);
	irq_hw_number_t hw = irqd_to_hwirq(d);

	gpiochip_enable_irq(gc, hw);
	update_bit(gi, INTC_ENABLE, hw, true);
}

static void gizmo_intc_ack(struct irq_data *d)
{
	wr(INTC_ACK, BIT(irqd_to_hwirq(d)));
}

static int gizmo_intc_set_type(struct irq_data *d, unsigned int type)
{
	struct gpio_chip *gc = irq_data_get_irq_chip_data(d);
	struct gizmo_intc *gi = gpiochip_get_data(gc);
	irq_hw_number_t hw = irqd_to_hwirq(d);
	bool edge, high, was_on;

	switch (type & IRQ_TYPE_SENSE_MASK) {
	case IRQ_TYPE_EDGE_RISING:	edge = true;  high = true;  break;
	case IRQ_TYPE_EDGE_FALLING:	edge = true;  high = false; break;
	case IRQ_TYPE_LEVEL_HIGH:	edge = false; high = true;  break;
	case IRQ_TYPE_LEVEL_LOW:	edge = false; high = false; break;
	default:
		return -EINVAL;	/* the FPGA has no both-edges mode */
	}

	was_on = rd(INTC_ENABLE) & BIT(hw);
	if (was_on)
		update_bit(gi, INTC_ENABLE, hw, false);
	update_bit(gi, INTC_EDGE, hw, edge);
	update_bit(gi, INTC_POLARITY, hw, high);
	wr(INTC_ACK, BIT(hw));
	if (was_on)
		update_bit(gi, INTC_ENABLE, hw, true);

	irq_set_handler_locked(d, edge ? handle_edge_irq : handle_level_irq);
	return 0;
}

static const struct irq_chip gizmo_intc_irqchip = {
	.name		= "gizmo-intc",
	.irq_mask	= gizmo_intc_mask,
	.irq_unmask	= gizmo_intc_unmask,
	.irq_ack	= gizmo_intc_ack,
	.irq_set_type	= gizmo_intc_set_type,
	.flags		= IRQCHIP_IMMUTABLE | IRQCHIP_SKIP_SET_WAKE,
	GPIOCHIP_IRQ_RESOURCE_HELPERS,
};

/*
 * Chained handler on the parent IRQ: dispatch every pending, enabled line and look again
 * until nothing is left, so a line that fires while we work isn't lost on an edge-triggered
 * parent. Level lines stay pending until their consumer has serviced the device; the flow
 * handler (handle_level_irq) masks them meanwhile, so they drop out of "pending & enabled".
 */
static void gizmo_intc_handler(struct irq_desc *desc)
{
	struct gpio_chip *gc = irq_desc_get_handler_data(desc);
	struct irq_chip *chip = irq_desc_get_chip(desc);
	unsigned long pending;
	unsigned int bit, rounds = 0;

	chained_irq_enter(chip, desc);
	while ((pending = rd(INTC_PENDING) & rd(INTC_ENABLE)) && rounds++ < 16)
		for_each_set_bit(bit, &pending, INTC_LINES)
			generic_handle_domain_irq(gc->irq.domain, bit);
	chained_irq_exit(chip, desc);
}

static int gizmo_intc_probe(struct platform_device *pdev)
{
	struct device *dev = &pdev->dev;
	struct gpio_irq_chip *girq;
	struct gizmo_intc *gi;
	int ret;

	gi = devm_kzalloc(dev, sizeof(*gi), GFP_KERNEL);
	if (!gi)
		return -ENOMEM;
	raw_spin_lock_init(&gi->lock);

	/* Quiet start: everything masked, nothing pending. Trigger types stay as they are. */
	wr(INTC_ENABLE, 0x00);
	wr(INTC_ACK, 0xff);

	gi->gc.label		= "gizmo-intc";
	gi->gc.parent		= dev;
	gi->gc.owner		= THIS_MODULE;
	gi->gc.base		= -1;
	gi->gc.ngpio		= INTC_LINES;
	gi->gc.names		= gizmo_intc_names;
	gi->gc.can_sleep	= false;
	gi->gc.get		= gizmo_intc_get;
	gi->gc.get_direction	= gizmo_intc_get_direction;
	gi->gc.direction_input	= gizmo_intc_direction_input;

	girq = &gi->gc.irq;
	gpio_irq_chip_set_chip(girq, &gizmo_intc_irqchip);
	girq->parent_handler = gizmo_intc_handler;
	girq->num_parents = 1;
	girq->parents = devm_kcalloc(dev, 1, sizeof(*girq->parents), GFP_KERNEL);
	if (!girq->parents)
		return -ENOMEM;
	girq->parents[0] = parent_irq;
	girq->default_type = IRQ_TYPE_NONE;
	girq->handler = handle_bad_irq;

	ret = devm_gpiochip_add_data(dev, &gi->gc, gi);
	if (ret)
		return dev_err_probe(dev, ret, "failed to add gpiochip\n");

	dev_info(dev, "%d interrupt lines on IRQ %d, levels 0x%02x\n",
		 INTC_LINES, parent_irq, rd(INTC_LEVEL));
	return 0;
}

static void gizmo_intc_remove(struct platform_device *pdev)
{
	wr(INTC_ENABLE, 0x00);
	wr(INTC_ACK, 0xff);
}

static struct platform_driver gizmo_intc_driver = {
	.driver	= { .name = "gizmo-intc" },
	.probe	= gizmo_intc_probe,
	.remove	= gizmo_intc_remove,
};

static int __init gizmo_intc_init(void)
{
	int ret;

	if (!request_region(CPLD_BASE + INTC_REG_FIRST, INTC_NREGS, "gizmo-intc"))
		return -EBUSY;

	if (rd(CPLD_SIG0) != 0xfa || rd(CPLD_SIG1) != 0xce) {
		pr_info("gizmo-intc: no Gizmo FPGA at 0x%x\n", CPLD_BASE);
		ret = -ENODEV;
		goto err_region;
	}

	ret = platform_driver_register(&gizmo_intc_driver);
	if (ret)
		goto err_region;

	gizmo_intc_pdev = platform_device_register_simple("gizmo-intc", PLATFORM_DEVID_NONE,
							  NULL, 0);
	if (IS_ERR(gizmo_intc_pdev)) {
		ret = PTR_ERR(gizmo_intc_pdev);
		goto err_driver;
	}
	return 0;

err_driver:
	platform_driver_unregister(&gizmo_intc_driver);
err_region:
	release_region(CPLD_BASE + INTC_REG_FIRST, INTC_NREGS);
	return ret;
}

static void __exit gizmo_intc_exit(void)
{
	platform_device_unregister(gizmo_intc_pdev);
	platform_driver_unregister(&gizmo_intc_driver);
	release_region(CPLD_BASE + INTC_REG_FIRST, INTC_NREGS);
}

module_init(gizmo_intc_init);
module_exit(gizmo_intc_exit);

MODULE_DESCRIPTION("FPGA interrupt controller of the Facebook FBG-1701 (Gizmo)");
MODULE_LICENSE("GPL");
