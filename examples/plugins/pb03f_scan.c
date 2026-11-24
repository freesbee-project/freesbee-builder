/*
 * Pin scan of the PB-03F-Kit (examples/pb03f-scan.yaml): every free GPIO is an input with a pull-up and its level
 * is printed on the console (UART0, 115200) when it changes. Press the button and read which pad moved.
 * The GPIO controller counts hardware indices, the pads are named as on the chip.
 */
#include <zephyr/device.h>
#include <zephyr/devicetree.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/kernel.h>
#include <zephyr/sys/printk.h>

#include "zb_user.h"

static const struct {
	uint8_t idx;
	const char *pad;
} cand[] = {
	{2, "P2"}, {3, "P3"}, {8, "P14"}, {9, "P15"}, {13, "P20"},
	{14, "P23"}, {15, "P24"}, {19, "P31"}, {20, "P32"}, {21, "P33"},
};

static int8_t last[ARRAY_SIZE(cand)];
static struct k_work_delayable scan_work;
static uint32_t beats;

static void scan_fn(struct k_work *work)
{
	const struct device *d = DEVICE_DT_GET(DT_NODELABEL(gpio0));

	for (size_t i = 0; i < ARRAY_SIZE(cand); i++) {
		int v = gpio_pin_get_raw(d, cand[i].idx);

		if (v != last[i]) {
			printk("%s (gpio %u): %d\n", cand[i].pad, cand[i].idx, v);
			last[i] = (int8_t)v;
		}
	}
	if (++beats % 250U == 0U) {
		printk("scan alive\n");
	}
	(void)k_work_reschedule(&scan_work, K_MSEC(20));
}

void zb_user_init(void)
{
	const struct device *d = DEVICE_DT_GET(DT_NODELABEL(gpio0));

	printk("pin scan: %u pads with a pull-up\n", (unsigned int)ARRAY_SIZE(cand));
	for (size_t i = 0; i < ARRAY_SIZE(cand); i++) {
		(void)gpio_pin_configure(d, cand[i].idx, GPIO_INPUT | GPIO_PULL_UP);
		last[i] = -1;
	}
	k_work_init_delayable(&scan_work, scan_fn);
	(void)k_work_reschedule(&scan_work, K_MSEC(100));
}
