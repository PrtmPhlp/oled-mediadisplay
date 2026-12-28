/*
 * ALSA plugin "tap": passes audio through untouched and copies it into a FIFO
 * at the moment the player writes it, i.e. before it is heard. The light show
 * reads that copy and so knows the music one sound-buffer length ahead.
 *
 * The copy never blocks: without a reader, or with a slow one, it is dropped.
 * The FIFO may appear or be replaced while music plays; the tap finds it again.
 *
 * Build:  gcc -O2 -fPIC -DPIC -shared -o libasound_module_pcm_tap.so pcm_tap.c -lasound
 * Use:    pcm_type.tap { lib "/usr/local/lib/libasound_module_pcm_tap.so" }
 *         pcm.x { type tap  slave.pcm "y"  fifo "/run/shairport-visualizer/early.pcm" }
 */
#define _GNU_SOURCE
#include <alsa/asoundlib.h>
#include <alsa/pcm_external.h>
#include <fcntl.h>
#include <stdint.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <unistd.h>

#define CHANNELS 2
#define CHUNK 4096 /* frames */
#define LOOK_EVERY 48000 /* frames between checks that the FIFO is still the same */
#define PIPE_BYTES (256 * 1024) /* room for the burst when playback starts */

typedef struct {
	snd_pcm_extplug_t ext;
	char *path;
	int fd;
	int room;
	dev_t device;
	ino_t inode;
	unsigned int frames;
	int32_t copy[CHUNK * CHANNELS];
} tap_t;

static void tap_find_fifo(tap_t *tap)
{
	struct stat now;
	int there = stat(tap->path, &now) == 0 && S_ISFIFO(now.st_mode);

	if (tap->fd >= 0 && there && now.st_dev == tap->device && now.st_ino == tap->inode)
		return;
	if (tap->fd >= 0)
		close(tap->fd);
	/* Read-write so that opening and writing work without a reader. */
	tap->fd = there ? open(tap->path, O_RDWR | O_NONBLOCK | O_CLOEXEC) : -1;
	if (tap->fd < 0)
		return;
	fcntl(tap->fd, F_SETPIPE_SZ, PIPE_BYTES);
	tap->room = fcntl(tap->fd, F_GETPIPE_SZ);
	tap->device = now.st_dev;
	tap->inode = now.st_ino;
}

static snd_pcm_sframes_t tap_transfer(snd_pcm_extplug_t *ext,
		const snd_pcm_channel_area_t *dst, snd_pcm_uframes_t dst_offset,
		const snd_pcm_channel_area_t *src, snd_pcm_uframes_t src_offset,
		snd_pcm_uframes_t size)
{
	tap_t *tap = ext->private_data;
	snd_pcm_uframes_t frame;
	int channel, used = 0, bytes;

	if (size > CHUNK)
		size = CHUNK;
	snd_pcm_areas_copy(dst, dst_offset, src, src_offset, CHANNELS, size, SND_PCM_FORMAT_S32_LE);
	tap->frames += size;
	if (tap->frames >= LOOK_EVERY) {
		tap->frames = 0;
		tap_find_fifo(tap);
	}
	if (tap->fd < 0)
		return size;
	for (channel = 0; channel < CHANNELS; channel++) {
		const char *base = (const char *)src[channel].addr + src[channel].first / 8;
		unsigned int step = src[channel].step / 8;
		for (frame = 0; frame < size; frame++)
			tap->copy[frame * CHANNELS + channel] =
				*(const int32_t *)(base + (src_offset + frame) * step);
	}
	/* Only whole chunks, so the reader never sees half a frame. */
	bytes = size * CHANNELS * sizeof(int32_t);
	if (ioctl(tap->fd, FIONREAD, &used) == 0 && used + bytes <= tap->room)
		if (write(tap->fd, tap->copy, bytes) < 0) { /* dropped */ }
	return size;
}

static int tap_close(snd_pcm_extplug_t *ext)
{
	tap_t *tap = ext->private_data;

	if (tap->fd >= 0)
		close(tap->fd);
	free(tap->path);
	free(tap);
	return 0;
}

static const snd_pcm_extplug_callback_t tap_callback = {
	.transfer = tap_transfer,
	.close = tap_close,
};

SND_PCM_PLUGIN_DEFINE_FUNC(tap)
{
	snd_config_iterator_t i, next;
	snd_config_t *slave = NULL;
	const char *fifo = NULL;
	tap_t *tap;
	int err;

	snd_config_for_each(i, next, conf) {
		snd_config_t *n = snd_config_iterator_entry(i);
		const char *id;
		if (snd_config_get_id(n, &id) < 0)
			continue;
		if (!strcmp(id, "comment") || !strcmp(id, "type") || !strcmp(id, "hint"))
			continue;
		if (!strcmp(id, "slave")) {
			slave = n;
			continue;
		}
		if (!strcmp(id, "fifo")) {
			snd_config_get_string(n, &fifo);
			continue;
		}
		SNDERR("tap: unknown field %s", id);
		return -EINVAL;
	}
	if (!slave || !fifo) {
		SNDERR("tap: slave and fifo are required");
		return -EINVAL;
	}
	tap = calloc(1, sizeof(*tap));
	if (!tap)
		return -ENOMEM;
	tap->path = strdup(fifo);
	tap->fd = -1;
	tap_find_fifo(tap);
	tap->ext.version = SND_PCM_EXTPLUG_VERSION;
	tap->ext.name = "Early tap for the light show";
	tap->ext.callback = &tap_callback;
	tap->ext.private_data = tap;
	err = snd_pcm_extplug_create(&tap->ext, name, root, slave, stream, mode);
	if (err < 0) {
		tap_close(&tap->ext);
		return err;
	}
	snd_pcm_extplug_set_param(&tap->ext, SND_PCM_EXTPLUG_HW_FORMAT, SND_PCM_FORMAT_S32_LE);
	snd_pcm_extplug_set_slave_param(&tap->ext, SND_PCM_EXTPLUG_HW_FORMAT, SND_PCM_FORMAT_S32_LE);
	snd_pcm_extplug_set_param(&tap->ext, SND_PCM_EXTPLUG_HW_CHANNELS, CHANNELS);
	snd_pcm_extplug_set_slave_param(&tap->ext, SND_PCM_EXTPLUG_HW_CHANNELS, CHANNELS);
	*pcmp = tap->ext.pcm;
	return 0;
}

SND_PCM_PLUGIN_SYMBOL(tap);
