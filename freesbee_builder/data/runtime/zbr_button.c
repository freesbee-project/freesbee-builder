/* SPDX-License-Identifier: Apache-2.0 */

#include <string.h>

#include "zbr_button.h"
#include "zbr_input.h"

#include "zb_common.h"
#include "os/ev_timer.h"
#include "zbapi/zb_api.h"
#include "zcl/general/zcl_level.h"
#include "zcl/general/zcl_onoff.h"
#include "zcl/general/zcl_scene.h"

#define CL_ONOFF       0x0006U
#define CL_LEVEL       0x0008U
#define CL_SCENES      0x0005U
#define CL_MULTISTATE  0x0012U
#define ATTR_PRESENT   0x0055U

#define LEVEL_RATE     50U     /* levels per second of a hold */
#define LEVEL_STEP     25U
#define MAX_CLICKS     5U
#define AFTER_MS       2000U   /* the binding's targets answer or poll us */

/* Where a command goes: the group when there is one, else the bindings of the endpoint. False: nowhere to send */
static bool dest(uint8_t ep, uint16_t cluster, uint16_t group, epInfo_t *dst)
{
	if (!zb_isDeviceJoinedNwk()) {
		return false;
	}
	memset(dst, 0, sizeof(*dst));
	dst->profileId = APP_HA_PROFILE_ID;
	if (group != 0U) {
		dst->dstAddrMode = APS_SHORT_GROUPADDR_NOEP;
		dst->dstAddr.shortAddr = group;
		return true;
	}
	if (!zb_bindingTblSearched(cluster, ep)) {
		return false;
	}
	dst->dstAddrMode = APS_DSTADDR_EP_NOTPRESETNT;
	return true;
}

static void level_send(const struct zbr_button *b, uint8_t what, bool up, uint16_t group)
{
	epInfo_t dst;

	if (!dest(b->ep, CL_LEVEL, group, &dst)) {
		return;
	}
	switch (what) {
	case 0: {                          /* move */
		move_t m = {.moveMode = up ? LEVEL_MOVE_UP : LEVEL_MOVE_DOWN, .rate = LEVEL_RATE};

		(void)zcl_level_moveWithOnOffCmd(b->ep, &dst, TRUE, &m);
		break;
	}
	case 1: {                          /* stop */
		stop_t s = {0};

		(void)zcl_level_stopWithOnOffCmd(b->ep, &dst, TRUE, &s);
		break;
	}
	default: {                         /* step */
		step_t s = {.stepMode = up ? LEVEL_STEP_UP : LEVEL_STEP_DOWN, .stepSize = LEVEL_STEP,
			    .transitionTime = 0xFFFFU};

		(void)zcl_level_stepWithOnOffCmd(b->ep, &dst, TRUE, &s);
		break;
	}
	}
	zbr_stay_awake(AFTER_MS);
}

static void onoff_send(const struct zbr_button *b, enum zbr_switch_action a, uint16_t group)
{
	epInfo_t dst;

	if (!dest(b->ep, CL_ONOFF, group, &dst)) {
		return;
	}
	switch (a) {
	case ZBR_SWITCH_ON:
		(void)zcl_onOff_onCmd(b->ep, &dst, TRUE);
		break;
	case ZBR_SWITCH_OFF:
		(void)zcl_onOff_offCmd(b->ep, &dst, TRUE);
		break;
	default:
		(void)zcl_onOff_toggleCmd(b->ep, &dst, TRUE);
		break;
	}
	zbr_stay_awake(AFTER_MS);
}

static void scene_send(const struct zbr_button *b, uint8_t scene, uint16_t group)
{
	epInfo_t dst;
	recallScene_t r = {.groupId = group, .transTime = 0U, .sceneId = scene};

	if (!dest(b->ep, CL_SCENES, group, &dst)) {
		return;
	}
	(void)zcl_scene_recallSceneCmd(b->ep, &dst, TRUE, &r);
	zbr_stay_awake(AFTER_MS);
}

/* The press goes out as a report whatever the value was before (a second "single" is still news) */
static void press_report(struct zbr_button *b, uint16_t value)
{
	epInfo_t dst;

	if (b->present_value == NULL) {
		return;
	}
	*b->present_value = value;
	zcl_setAttrVal(b->ep, CL_MULTISTATE, ATTR_PRESENT, (uint8_t *)b->present_value);
	if (dest(b->ep, CL_MULTISTATE, 0U, &dst)) {
		(void)zcl_sendReportCmd(b->ep, &dst, TRUE, ZCL_FRAME_SERVER_CLIENT_DIR, CL_MULTISTATE, ATTR_PRESENT,
					ZCL_DATA_TYPE_UINT16, (uint8_t *)b->present_value);
	}
	zbr_stay_awake(AFTER_MS);
}

static void finish(struct zbr_button *b)
{
	b->pending = false;
	b->held = false;
	b->count = 0U;
}

/* A gesture of the clicks mode: the command of it to the group (or the bindings) it is set for */
static void gesture_fire(const struct zbr_button *b, unsigned int g)
{
	const struct zbr_gesture *x = &b->gest[g];
	uint16_t grp = *x->group;
	bool hold = g == ZBR_G_HOLD;

	switch (*x->cmd) {
	case ZBR_CMD_TOGGLE:
		onoff_send(b, ZBR_SWITCH_TOGGLE, grp);
		break;
	case ZBR_CMD_ON:
		onoff_send(b, ZBR_SWITCH_ON, grp);
		break;
	case ZBR_CMD_OFF:
		onoff_send(b, ZBR_SWITCH_OFF, grp);
		break;
	case ZBR_CMD_BRIGHTER:
		level_send(b, hold ? 0U : 2U, true, grp);
		break;
	case ZBR_CMD_DIMMER:
		level_send(b, hold ? 0U : 2U, false, grp);
		break;
	case ZBR_CMD_SCENE:
		scene_send(b, *x->scene, grp);
		break;
	default:
		break;
	}
}

/* The clicks of the gesture: 1 single, 2 double, more triple */
static unsigned int click_gesture(uint8_t count)
{
	return count <= 1U ? ZBR_G_SINGLE : (count == 2U ? ZBR_G_DOUBLE : ZBR_G_TRIPLE);
}

static int timer_cb(void *arg)
{
	struct zbr_button *b = arg;
	bool up = b->gesture_mode == ZBR_BTN_LEVEL_UP;

	b->timer = NULL;
	if (b->down) {                     /* the hold time ran out under the finger */
		b->held = true;
		if (b->gesture_mode == ZBR_BTN_MULTI) {
			press_report(b, ZBR_PRESS_HOLD);
		} else if (b->gesture_mode == ZBR_BTN_CLICKS) {
			gesture_fire(b, ZBR_G_HOLD);
		} else {
			level_send(b, 0U, up, 0U);
		}
		return -1;
	}
	/* the window after the last release is over: the clicks are counted */
	if (b->gesture_mode == ZBR_BTN_MULTI) {
		press_report(b, MIN(b->count, MAX_CLICKS));
	} else if (b->gesture_mode == ZBR_BTN_CLICKS) {
		gesture_fire(b, click_gesture(b->count));
	} else if (b->count == 1U) {
		zbr_switch_send(b->ep, up ? ZBR_SWITCH_ON : ZBR_SWITCH_OFF);
	} else if (b->count == 2U) {
		level_send(b, 2U, up, 0U);
	}
	finish(b);
	return -1;
}

static void arm(struct zbr_button *b, uint16_t ms)
{
	if (b->timer != NULL) {
		(void)ev_timer_taskCancel((ev_timer_event_t **)&b->timer);
	}
	b->timer = ev_timer_taskPost(timer_cb, b, ms);
}

void zbr_button_event(struct zbr_button *b, bool active)
{
	if (active) {
		if (!b->pending) {
			uint8_t m = *b->mode;

			b->gesture_mode = (m < ZBR_BTN_MODES && (b->allowed & BIT(m)) != 0U) ? m : b->default_mode;
			b->pending = true;
			b->count = 0U;
			b->held = false;
		}
		b->down = true;
		switch (b->gesture_mode) {
		case ZBR_BTN_TOGGLE:
			zbr_switch_send(b->ep, b->action);
			b->pending = false;
			break;
		case ZBR_BTN_MOMENTARY:
			zbr_switch_send(b->ep, b->action);
			break;
		case ZBR_BTN_SCENE:
			scene_send(b, *b->scene_id, *b->group_id);
			b->pending = false;
			break;
		default:
			b->count++;
			arm(b, b->hold_ms);
			zbr_stay_awake((uint32_t)b->hold_ms + b->window_ms + AFTER_MS);
			break;
		}
		return;
	}

	if (!b->down) {
		return;
	}
	b->down = false;
	switch (b->gesture_mode) {
	case ZBR_BTN_MOMENTARY:
		if (b->release >= 0) {
			zbr_switch_send(b->ep, (enum zbr_switch_action)b->release);
		}
		b->pending = false;
		break;
	case ZBR_BTN_MULTI:
	case ZBR_BTN_CLICKS:
	case ZBR_BTN_LEVEL_UP:
	case ZBR_BTN_LEVEL_DOWN:
		if (b->held) {                 /* the end of a hold */
			if (b->timer != NULL) {
				(void)ev_timer_taskCancel((ev_timer_event_t **)&b->timer);
			}
			if (b->gesture_mode == ZBR_BTN_MULTI) {
				press_report(b, ZBR_PRESS_RELEASE);
			} else if (b->gesture_mode == ZBR_BTN_CLICKS) {
				uint8_t hold = *b->gest[ZBR_G_HOLD].cmd;

				if (hold == ZBR_CMD_BRIGHTER || hold == ZBR_CMD_DIMMER) {
					level_send(b, 1U, false, *b->gest[ZBR_G_HOLD].group);
				}
			} else {
				level_send(b, 1U, false, 0U);
			}
			finish(b);
		} else if (b->gesture_mode == ZBR_BTN_CLICKS && b->count == 1U &&
			   *b->gest[ZBR_G_DOUBLE].cmd == ZBR_CMD_NONE && *b->gest[ZBR_G_TRIPLE].cmd == ZBR_CMD_NONE) {
			/* nothing waits for a second click: the single one goes out now, not after the window */
			if (b->timer != NULL) {
				(void)ev_timer_taskCancel((ev_timer_event_t **)&b->timer);
			}
			gesture_fire(b, ZBR_G_SINGLE);
			finish(b);
		} else {                       /* a click: wait for the next one */
			arm(b, b->window_ms);
			zbr_stay_awake((uint32_t)b->window_ms + AFTER_MS);
		}
		break;
	default:
		break;
	}
}
