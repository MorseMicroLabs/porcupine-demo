/**
 * @file
 * @brief Emulated SoC die temperature sensor
 * @copyright 2026 Embeint Holdings Pty Ltd
 * @author Jordan Yates <jordan@embeint.com>
 *
 * SPDX-License-Identifier: FSL-1.1-ALv2
 *
 * Each sample fetch moves the temperature by a small random step, with a pull back towards
 * the nominal temperature, so that readings drift realistically without running away.
 */

#define DT_DRV_COMPAT embeint_die_temp_sim

#include <zephyr/device.h>
#include <zephyr/drivers/sensor.h>
#include <zephyr/random/random.h>
#include <zephyr/sys/util.h>

/* Temperatures in milli-degrees Celsius */
#define TEMP_NOMINAL_MDEG  35000
#define TEMP_MIN_MDEG      20000
#define TEMP_MAX_MDEG      50000
/* Maximum random change per sample */
#define TEMP_STEP_MAX_MDEG 300
/* Fraction (1 / N) of the offset from nominal that is removed each sample */
#define TEMP_REVERSION_DIV 16

struct die_temp_sim_data {
	int32_t temperature_mdeg;
};

static int die_temp_sim_sample_fetch(const struct device *dev, enum sensor_channel chan)
{
	struct die_temp_sim_data *data = dev->data;
	int32_t step;

	if ((chan != SENSOR_CHAN_ALL) && (chan != SENSOR_CHAN_DIE_TEMP)) {
		return -ENOTSUP;
	}

	/* Random step in [-TEMP_STEP_MAX_MDEG, TEMP_STEP_MAX_MDEG] */
	step = (int32_t)(sys_rand32_get() % (2 * TEMP_STEP_MAX_MDEG + 1)) - TEMP_STEP_MAX_MDEG;
	/* Pull back towards the nominal temperature */
	step -= (data->temperature_mdeg - TEMP_NOMINAL_MDEG) / TEMP_REVERSION_DIV;

	data->temperature_mdeg = CLAMP(data->temperature_mdeg + step, TEMP_MIN_MDEG, TEMP_MAX_MDEG);
	return 0;
}

static int die_temp_sim_channel_get(const struct device *dev, enum sensor_channel chan,
				    struct sensor_value *val)
{
	struct die_temp_sim_data *data = dev->data;

	if (chan != SENSOR_CHAN_DIE_TEMP) {
		return -ENOTSUP;
	}

	return sensor_value_from_milli(val, data->temperature_mdeg);
}

static DEVICE_API(sensor, die_temp_sim_api) = {
	.sample_fetch = die_temp_sim_sample_fetch,
	.channel_get = die_temp_sim_channel_get,
};

static int die_temp_sim_init(const struct device *dev)
{
	struct die_temp_sim_data *data = dev->data;

	data->temperature_mdeg = TEMP_NOMINAL_MDEG;
	return 0;
}

#define DIE_TEMP_SIM_DEFINE(inst)                                                                  \
	static struct die_temp_sim_data die_temp_sim_data_##inst;                                  \
	SENSOR_DEVICE_DT_INST_DEFINE(inst, die_temp_sim_init, NULL, &die_temp_sim_data_##inst,     \
				     NULL, POST_KERNEL, CONFIG_SENSOR_INIT_PRIORITY,               \
				     &die_temp_sim_api);

DT_INST_FOREACH_STATUS_OKAY(DIE_TEMP_SIM_DEFINE)
