/* SPDX-License-Identifier: Apache-2.0 */
/*
 * A button that sends more than one command: the gesture engine of an On/Off switch endpoint.
 *
 * zbr_button_event() takes the debounced level of the pin. The mode is read when a gesture starts (the first
 * press) and kept until it ends, so a write from the coordinator in the middle of a double click does not
 * split it. Everything runs on the Zigbee thread (the input callback and the timer both do).
 *
 *   toggle         the press sends `action`                         no waiting
 *   momentary      the press sends `action`, the release `release`  no waiting
 *   scene          the press recalls a scene                        no waiting
 *   multifunction  hold, single .. quintuple, release go out as the Multistate Input present value; the click
 *                  is known only when the window after the last release is over
 *   level_up/down  single: On/Off, double: a Level step, hold: a Level move, release: a stop
 *   clicks         every gesture (single, double, triple, hold) has its own command and its own group; the
 *                  single click goes out at once when double and triple do nothing
 *
 * A sleepy device is kept awake from the first press to the end of the window (and the hold).
 */
#pragma once

#include "app_common.h"
#include "zbr_switch.h"

enum zbr_button_mode {
	ZBR_BTN_TOGGLE,
	ZBR_BTN_MOMENTARY,
	ZBR_BTN_MULTI,
	ZBR_BTN_LEVEL_UP,
	ZBR_BTN_LEVEL_DOWN,
	ZBR_BTN_SCENE,
	ZBR_BTN_CLICKS,
	ZBR_BTN_MODES,
};

/* What a gesture of the clicks mode does */
enum zbr_cmd {
	ZBR_CMD_NONE,
	ZBR_CMD_TOGGLE,
	ZBR_CMD_ON,
	ZBR_CMD_OFF,
	ZBR_CMD_BRIGHTER,   /* a click: a Level step up; the hold: a Level move up, stopped by the release */
	ZBR_CMD_DIMMER,
	ZBR_CMD_SCENE,
	ZBR_CMDS,
};

enum zbr_gesture_id { ZBR_G_SINGLE, ZBR_G_DOUBLE, ZBR_G_TRIPLE, ZBR_G_HOLD, ZBR_G_N };

/* One gesture of the clicks mode: settings the coordinator may write (or constants) */
struct zbr_gesture {
	const uint8_t *cmd;        /* enum zbr_cmd */
	const uint16_t *group;     /* 0: the bindings of the endpoint, else the group, no binding needed */
	const uint8_t *scene;
};

/* Multistate Input present values of the multifunction mode */
#define ZBR_PRESS_HOLD    0U
#define ZBR_PRESS_RELEASE 255U

struct zbr_button {
	uint8_t ep;
	const uint8_t *mode;       /* enum zbr_button_mode: a settings attribute, or a constant */
	uint8_t allowed;           /* bit mask of the modes the coordinator may pick; another value falls back */
	uint8_t default_mode;
	uint8_t action;            /* enum zbr_switch_action, of toggle and momentary */
	int8_t release;            /* enum zbr_switch_action of the release in momentary, -1 none */
	const uint8_t *scene_id;
	const uint16_t *group_id;  /* 0: the binding of the endpoint */
	uint16_t window_ms;        /* between the clicks of one gesture */
	uint16_t hold_ms;          /* pressed this long is a hold */
	uint16_t *present_value;   /* the Multistate Input attribute of the endpoint, NULL without one */
	struct zbr_gesture gest[ZBR_G_N];   /* the clicks mode */

	/* private */
	void *timer;
	uint8_t gesture_mode;
	uint8_t count;
	bool pending;              /* a gesture is under way: down, or its window is open */
	bool down;
	bool held;
};

void zbr_button_event(struct zbr_button *b, bool active);
