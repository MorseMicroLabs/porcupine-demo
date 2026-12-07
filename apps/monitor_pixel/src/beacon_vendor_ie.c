/**
 * @file
 * @copyright 2026 Embeint Holdings Pty Ltd
 * @author Jordan Yates <jordan@embeint.com>
 *
 * SPDX-License-Identifier: FSL-1.1-ALv2
 *
 * Report the contents of Vendor Specific IEs with a given OUI in AP beacons.
 *
 * The AP adds the IE to its long beacons, for example with
 * `morse_cli vendor_ie -a 4D4D42<payload> -b`, and removes it with `morse_cli vendor_ie -c -b`.
 */

#include <string.h>

#include <zephyr/init.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/net/net_if.h>
#include <zephyr/net/net_mgmt.h>
#include <zephyr/sys/byteorder.h>

#include "mmutils.h"
#include "mmwlan.h"

LOG_MODULE_REGISTER(beacon_ie, LOG_LEVEL_INF);

/* Hold the RGB LED red, implemented in main.c */
void rgb_led_alert(void);

/* Maximum vendor payload (after the OUI) that is stored and reported */
#define VENDOR_PAYLOAD_MAX 32

static void filter_install(struct k_work *work);
static void payload_report(struct k_work *work);

static K_WORK_DEFINE(filter_install_work, filter_install);
static K_WORK_DEFINE(payload_report_work, payload_report);
static struct net_mgmt_event_callback l4_cb;
/* Must not be modified while installed */
static struct mmwlan_beacon_vendor_ie_filter filter;
static struct k_spinlock payload_lock;
static uint8_t payload[VENDOR_PAYLOAD_MAX];
/* Negative until the first matching beacon is received */
static int payload_len = -1;

static void beacon_vendor_ie_cb(const uint8_t *ies, uint32_t ies_len, void *arg)
{
	int offset = mm_find_vendor_specific_ie(ies, ies_len, filter.ouis[0], MMWLAN_OUI_SIZE);
	const uint8_t *data;
	int len;

	/* Element ID, length, OUI, payload. mm_find_vendor_specific_ie validates that the IE
	 * does not extend past the end of the buffer.
	 */
	if ((offset < 0) || (ies[offset + 1] < MMWLAN_OUI_SIZE)) {
		return;
	}
	len = MIN(ies[offset + 1] - MMWLAN_OUI_SIZE, VENDOR_PAYLOAD_MAX);
	data = &ies[offset + 2 + MMWLAN_OUI_SIZE];

	/* Runs in the MMWLAN processing loop for every matching beacon, only defer on changes */
	K_SPINLOCK(&payload_lock) {
		if ((len != payload_len) || (memcmp(data, payload, len) != 0)) {
			memcpy(payload, data, len);
			payload_len = len;
			k_work_submit(&payload_report_work);
		}
	}
}

static void payload_report(struct k_work *work)
{
	uint8_t data[VENDOR_PAYLOAD_MAX];
	int len;

	K_SPINLOCK(&payload_lock) {
		len = payload_len;
		memcpy(data, payload, len);
	}
	LOG_HEXDUMP_WRN(data, len, "Beacon vendor IE payload");
	rgb_led_alert();
}

static void filter_install(struct k_work *work)
{
	enum mmwlan_status status = mmwlan_update_beacon_vendor_ie_filter(&filter);

	if (status != MMWLAN_SUCCESS) {
		LOG_ERR("Failed to install beacon vendor IE filter (%d)", status);
	}
}

static void l4_event_handler(struct net_mgmt_event_callback *cb, uint64_t mgmt_event,
			     struct net_if *iface)
{
	/* MMWLAN is only initialised once the interface is brought up. The filter is retained
	 * across reconnections, reinstalling it handles the stack being reinitialised.
	 * Installation blocks on the MMWLAN processing loop, so it is not run from this context.
	 */
	k_work_submit(&filter_install_work);
}

static int beacon_vendor_ie_init(void)
{
	filter.cb = beacon_vendor_ie_cb;
	filter.n_ouis = 1;
	sys_put_be24(CONFIG_MONITOR_PIXEL_BEACON_VENDOR_OUI, filter.ouis[0]);

	net_mgmt_init_event_callback(&l4_cb, l4_event_handler, NET_EVENT_L4_CONNECTED);
	net_mgmt_add_event_callback(&l4_cb);
	return 0;
}

/* Registered before main() brings the network interfaces up */
SYS_INIT(beacon_vendor_ie_init, APPLICATION, 0);
