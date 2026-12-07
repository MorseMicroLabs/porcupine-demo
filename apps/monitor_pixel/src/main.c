/**
 * @file
 * @copyright 2026 Embeint Holdings Pty Ltd
 * @author Jordan Yates <jordan@embeint.com>
 *
 * SPDX-License-Identifier: FSL-1.1-ALv2
 */

#include <string.h>

#include <zephyr/kernel.h>
#include <zephyr/drivers/led.h>
#include <zephyr/logging/log.h>
#include <zephyr/net/net_if.h>
#include <zephyr/net/net_mgmt.h>
#include <zephyr/net/conn_mgr_connectivity.h>

#include <infuse/data_logger/backend/epacket.h>
#include <infuse/data_logger/high_level/tdf.h>
#include <infuse/drivers/watchdog.h>
#include <infuse/epacket/interface.h>
#include <infuse/epacket/packet.h>
#include <infuse/fs/kv_store.h>
#include <infuse/fs/kv_types.h>
#include <infuse/identifiers.h>
#include <infuse/rpc/commands/led_set.h>
#include <infuse/states.h>
#include <infuse/task_runner/runner.h>
#include <infuse/task_runner/tasks/infuse_tasks.h>
#include <infuse/zbus/channels.h>

LOG_MODULE_REGISTER(app, LOG_LEVEL_INF);

/* How long the LED is on for each TDF packet result */
#define TDF_BLINK_DURATION K_MSEC(200)

/* Duration of each colour in the boot LED sequence */
#define BOOT_SHOW_STEP K_MSEC(250)

/* Red LED pulse while network connectivity is down */
#define DISCONNECTED_PULSE_ON  K_MSEC(100)
#define DISCONNECTED_PULSE_OFF K_MSEC(900)

/* Event bit set while network connectivity is down */
#define NET_EVENT_BIT_DISCONNECTED BIT(0)

/* Application state: LED flashes for each TDF packet result (set on boot) */
#define APP_STATE_LED_FLASH   (INFUSE_STATES_APP_START + 0)
/* Application state: TDF packets request an acknowledgment from the server (set on boot) */
#define APP_STATE_ACK_REQUEST (INFUSE_STATES_APP_START + 1)

/* How long the LED is held red by rgb_led_alert() */
#define LED_ALERT_DURATION K_SECONDS(1)

static void led_blink_end(struct k_work *work);
static void led_alert_end(struct k_work *work);

static K_WORK_DELAYABLE_DEFINE(led_blink_work, led_blink_end);
static K_WORK_DELAYABLE_DEFINE(led_alert_work, led_alert_end);
static K_MUTEX_DEFINE(led_lock);
static struct epacket_interface_cb epacket_cb;
static struct infuse_state_cb state_cb;
static struct net_mgmt_event_callback l4_cb;
static K_EVENT_DEFINE(net_state);
static bool led_alert_active;
/* The boot sequence runs while the network connects, and owns the LED until it completes */
static bool led_boot_show_active = true;

static const struct device *rgb_led = DEVICE_DT_GET(DT_ALIAS(rgb_led));

static void rgb_led_write(uint8_t r, uint8_t g, uint8_t b)
{
	const uint8_t color[3] = {r, g, b};

	(void)led_set_color(rgb_led, 0, ARRAY_SIZE(color), color);
}

static void rgb_led_set(uint8_t r, uint8_t g, uint8_t b)
{
	k_mutex_lock(&led_lock, K_FOREVER);
	/* Alerts and the boot sequence take priority over all other LED outputs */
	if (!led_alert_active && !led_boot_show_active) {
		rgb_led_write(r, g, b);
	}
	k_mutex_unlock(&led_lock);
}

static void led_set_rpc_override(bool override)
{
#ifdef CONFIG_INFUSE_RPC_COMMAND_LED_SET
	infuse_rpc_command_led_set_override(override);
#endif /* CONFIG_INFUSE_RPC_COMMAND_LED_SET */
}

void rgb_led_alert(void)
{
	k_mutex_lock(&led_lock, K_FOREVER);
	/* Stop the led_set RPC from overwriting the alert */
	led_set_rpc_override(true);
	led_alert_active = true;
	rgb_led_write(255, 0, 0);
	k_mutex_unlock(&led_lock);
	/* Repeated alerts extend the hold */
	k_work_reschedule(&led_alert_work, LED_ALERT_DURATION);
}

static void led_alert_end(struct k_work *work)
{
	k_mutex_lock(&led_lock, K_FOREVER);
	led_alert_active = false;
	/* A boot sequence still in progress resumes at its next colour */
	if (!led_boot_show_active) {
		rgb_led_write(0, 0, 0);
		/* Restore any led_set RPC pattern that is still active */
		led_set_rpc_override(false);
	}
	k_mutex_unlock(&led_lock);
}

static void led_blink_end(struct k_work *work)
{
	rgb_led_set(0, 0, 0);
}

static void tdf_ack_request_update(bool ack_request)
{
	/* Without an acknowledgment request, the TX result is reported once the packet is sent */
	logger_epacket_flags_set(DEVICE_DT_GET(DT_NODELABEL(data_logger_udp)),
				 ack_request ? EPACKET_FLAGS_ACK_REQUEST : 0);
}

static void app_state_set(enum infuse_state state, bool already, uint16_t timeout, void *user_ctx)
{
	if (state == APP_STATE_ACK_REQUEST) {
		tdf_ack_request_update(true);
	}
}

static void app_state_cleared(enum infuse_state state, void *user_ctx)
{
	/* Turn off any flash in progress when flashing is disabled */
	if (state == APP_STATE_LED_FLASH) {
		k_work_cancel_delayable(&led_blink_work);
		rgb_led_set(0, 0, 0);
	} else if (state == APP_STATE_ACK_REQUEST) {
		tdf_ack_request_update(false);
	}
}

static void udp_tx_result(const struct net_buf *buf, int result, void *user_ctx)
{
	const struct epacket_tx_metadata *meta = net_buf_user_data(buf);

	if (meta->type != INFUSE_TDF) {
		return;
	}
	if (result != 0) {
		LOG_WRN("TDF packet not acknowledged (%d)", result);
	}
	if (!infuse_state_get(APP_STATE_LED_FLASH)) {
		return;
	}
	/* Blink the LED for each TDF packet, green/blue if the server acknowledged it (or it was
	 * sent, without APP_STATE_ACK_REQUEST), red if the packet failed to send or the
	 * acknowledgment timed out.
	 */
	if (result == 0) {
		if (IS_ENABLED(CONFIG_MONITOR_PIXEL_LED_BLUE_ACK)) {
			rgb_led_set(0, 0, 255);
		} else {
			rgb_led_set(0, 255, 0);
		}
	} else {
		rgb_led_set(255, 0, 0);
	}
	k_work_reschedule(&led_blink_work, TDF_BLINK_DURATION);
}

static void udp_interface_state(uint16_t current_max_payload, void *user_ctx)
{
	static bool first_connection = true;

	if (current_max_payload == 0 || !first_connection) {
		return;
	}
	first_connection = false;

	/* Announce the device as soon as it can reach the server after boot, rather than
	 * waiting for the next periodic TDF logger run.
	 */
	LOG_INF("Boot announce");
	task_tdf_logger_manual_run(TDF_DATA_LOGGER_UDP, 0, TASK_TDF_LOGGER_LOG_ANNOUNCE, NULL);
	tdf_data_logger_flush(TDF_DATA_LOGGER_UDP);
}

static void l4_event_handler(struct net_mgmt_event_callback *cb, uint64_t mgmt_event,
			     struct net_if *iface)
{
	if (mgmt_event == NET_EVENT_L4_CONNECTED) {
		LOG_INF("Network connected");
		k_event_clear(&net_state, NET_EVENT_BIT_DISCONNECTED);
	} else if (mgmt_event == NET_EVENT_L4_DISCONNECTED) {
		LOG_INF("Network disconnected");
		k_event_post(&net_state, NET_EVENT_BIT_DISCONNECTED);
	}
}

static void boot_led_show(void)
{
	static const uint8_t colors[][3] = {
		{255, 0, 0}, {0, 255, 0}, {0, 0, 255}, {255, 255, 0}, {0, 255, 255}, {255, 0, 255},
	};

	for (int i = 0; i < ARRAY_SIZE(colors); i++) {
		k_mutex_lock(&led_lock, K_FOREVER);
		/* Alerts still take priority over the boot sequence */
		if (!led_alert_active) {
			rgb_led_write(colors[i][0], colors[i][1], colors[i][2]);
		}
		k_mutex_unlock(&led_lock);
		k_sleep(BOOT_SHOW_STEP);
	}

	/* Hand the LED over to the packet results and the led_set RPC */
	k_mutex_lock(&led_lock, K_FOREVER);
	led_boot_show_active = false;
	if (!led_alert_active) {
		rgb_led_write(0, 0, 0);
		led_set_rpc_override(false);
	}
	k_mutex_unlock(&led_lock);
}

/* Battery channel read by the task runner auto iteration (no battery on supported boards) */
INFUSE_ZBUS_CHAN_DEFINE(INFUSE_ZBUS_CHAN_BATTERY);

static const struct task_schedule schedules[] = {
	{
		/* Runs on the first iteration (IGNORE_FIRST) and is listed before the TDF logger,
		 * so that a measurement is available for the first report.
		 */
		.task_id = TASK_ID_SOC_TEMPERATURE,
		.validity = TASK_VALID_ALWAYS,
		.periodicity_type = TASK_PERIODICITY_LOCKOUT,
		.periodicity.lockout.lockout_s = TASK_RUNNER_LOCKOUT_IGNORE_FIRST | 15,
	},
	{
		.task_id = TASK_ID_TDF_LOGGER,
		.validity = TASK_VALID_ALWAYS,
		.periodicity_type = TASK_PERIODICITY_FIXED,
		.periodicity.fixed.period_s = 5,
		.task_args.tdf_logger =
			{
				.loggers = TDF_DATA_LOGGER_UDP,
				.tdfs = TASK_TDF_LOGGER_LOG_ANNOUNCE |
					TASK_TDF_LOGGER_LOG_NET_CONN |
					TASK_TDF_LOGGER_LOG_SOC_TEMPERATURE,
			},
	},
};

TASK_SCHEDULE_STATES_DEFINE(states, schedules);
TASK_RUNNER_TASKS_DEFINE(app_tasks, app_tasks_data, (TDF_LOGGER_TASK, NULL),
			 (SOC_TEMPERATURE_TASK, DEVICE_DT_GET(DT_ALIAS(die_temp0))));

#ifdef CONFIG_WIFI
static void wifi_credentials_store(void)
{
	KV_STRING_CONST(ssid, CONFIG_MONITOR_PIXEL_WIFI_SSID);
	KV_STRING_CONST(psk, CONFIG_MONITOR_PIXEL_WIFI_PSK);

	if (strlen(CONFIG_MONITOR_PIXEL_WIFI_SSID) == 0) {
		/* Use the network already in the KV store */
		return;
	}

	/* Writes are no-ops if the values are unchanged */
	(void)KV_STORE_WRITE(KV_KEY_WIFI_SSID, &ssid);
	if (strlen(CONFIG_MONITOR_PIXEL_WIFI_PSK) == 0) {
		/* Open network */
		(void)kv_store_delete(KV_KEY_WIFI_PSK);
	} else {
		(void)KV_STORE_WRITE(KV_KEY_WIFI_PSK, &psk);
	}
}
#endif /* CONFIG_WIFI */

#ifdef CONFIG_MONITOR_PIXEL_SPOOF_WIFI_MAC
static void wifi_mac_spoof(void)
{
	uint64_t device_id = infuse_device_id();
	KV_KEY_TYPE(KV_KEY_WIFI_MAC) mac;

	/* Locally administered unicast prefix, then the lower 40 bits of the device ID */
	mac.mac[0] = 0x02;
	for (int i = 1; i < ARRAY_SIZE(mac.mac); i++) {
		mac.mac[i] = device_id >> (8 * (ARRAY_SIZE(mac.mac) - 1 - i));
	}
	/* Write is a no-op if the value is unchanged */
	(void)KV_STORE_WRITE(KV_KEY_WIFI_MAC, &mac);
	LOG_INF("Spoofed WiFi MAC %02x:%02x:%02x:%02x:%02x:%02x", mac.mac[0], mac.mac[1],
		mac.mac[2], mac.mac[3], mac.mac[4], mac.mac[5]);
}
#endif /* CONFIG_MONITOR_PIXEL_SPOOF_WIFI_MAC */

int main(void)
{
	/* Start watchdog */
	infuse_watchdog_start();

	/* Stop the led_set RPC from interrupting the boot sequence (see boot_led_show) */
	led_set_rpc_override(true);

#ifdef CONFIG_WIFI
	/* Network to connect to */
	wifi_credentials_store();
#endif /* CONFIG_WIFI */

#ifdef CONFIG_MONITOR_PIXEL_SPOOF_WIFI_MAC
	/* MAC address for the demo tools, before the server can query it */
	wifi_mac_spoof();
#endif /* CONFIG_MONITOR_PIXEL_SPOOF_WIFI_MAC */

	/* LED flashing and TDF acknowledgment requests default to enabled, and can be disabled
	 * remotely through the `infuse_states_update` RPC.
	 */
	state_cb.state_set = app_state_set;
	state_cb.state_cleared = app_state_cleared;
	infuse_state_register_callback(&state_cb);
	infuse_state_set(APP_STATE_LED_FLASH);
	infuse_state_set(APP_STATE_ACK_REQUEST);

	/* Blink the LED with the result of each TDF packet. Announce the device on the first
	 * connection to the server.
	 */
	epacket_cb.interface_state = udp_interface_state;
	epacket_cb.tx_result = udp_tx_result;
	epacket_register_callback(DEVICE_DT_GET(DT_NODELABEL(epacket_udp)), &epacket_cb);

	/* Track network connectivity for the disconnected LED pulse. Registered before any
	 * interface is brought up so that the initial connection event is not missed.
	 */
	k_event_post(&net_state, NET_EVENT_BIT_DISCONNECTED);
	net_mgmt_init_event_callback(&l4_cb, l4_event_handler,
				     NET_EVENT_L4_CONNECTED | NET_EVENT_L4_DISCONNECTED);
	net_mgmt_add_event_callback(&l4_cb);

#ifdef CONFIG_NET_NATIVE_OFFLOADED_SOCKETS
	/* The native offloaded sockets interface has no IP address of its own, as all
	 * traffic is routed through the host. Assign a placeholder address so that the
	 * connection manager reports L4 connectivity to the ePacket UDP interface.
	 */
	struct net_in_addr addr;

	net_addr_pton(NET_AF_INET, "192.0.2.1", &addr);
	net_if_ipv4_addr_add(net_if_get_default(), &addr, NET_ADDR_MANUAL, 0);
#endif /* CONFIG_NET_NATIVE_OFFLOADED_SOCKETS */

	/* Always want network connectivity */
	conn_mgr_all_if_up(true);
	conn_mgr_all_if_connect(true);

	/* Initialise task runner */
	task_runner_init(schedules, states, ARRAY_SIZE(schedules), app_tasks, app_tasks_data,
			 ARRAY_SIZE(app_tasks));

	/* Start auto iteration */
	task_runner_start_auto_iterate();

	/* Visual indication that the application has booted, shown after the network has been
	 * brought up so that it does not delay the first connection.
	 */
	boot_led_show();

	/* Pulse the red LED while network connectivity is down */
	for (;;) {
		(void)k_event_wait(&net_state, NET_EVENT_BIT_DISCONNECTED, false, K_FOREVER);
		rgb_led_set(255, 0, 0);
		k_sleep(DISCONNECTED_PULSE_ON);
		rgb_led_set(0, 0, 0);
		k_sleep(DISCONNECTED_PULSE_OFF);
	}
}
