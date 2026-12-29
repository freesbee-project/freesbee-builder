/* SPDX-License-Identifier: Apache-2.0 */


#include <zephyr/kernel.h>
#include <zephyr/zigbee/zb_search.h>

#include "zbr_service.h"
#include "app_bdb.h"
#include "app_common.h"
#include "zb_gen.h"

#include "zb_common.h"
#include "zbapi/zb_api.h"

void zbr_service_hold(void)
{
	/* The window first: the leave below ends in app_bdb_network_left(), which searches in a window */
	zb_search_start(ZB_SEARCH_WINDOW_MS);

	if (zb_isDeviceJoinedNwk()) {
		/* leave, erase the NV, reset; the stack reports it to the application */
		zb_factoryReset();
	}
}

/* Overridden by the generated code, which knows what to reset */
__weak void zbr_network_left(void)
{
}

/* The search window of the module: the LED blinks while it is open */
void zb_search_hook_opened(void)
{
	app_led_search_start();
}

/* A search at power-on only after the power was applied, not after a wake from sleep */
bool zb_search_hook_cold_boot(void)
{
	return zbr_chip_cold_boot();
}
