// SPDX-License-Identifier: GPL-2.0-only
/* Compile the actual EVDI ioctls against fault-injectable host stubs.
 * Only the GPU driver may publish job fences on the original reservation.
 * Deliberately omit dma_resv_add_fence so inserting a software fence fails
 * the build. Real GPU synchronisation needs separate Radeon tests.
 */
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <libdrm/drm_fourcc.h>
#include "evdi-shared-capture.h"

typedef uint64_t u64;
#define U64_MAX UINT64_MAX
#define GFP_KERNEL 0
#define READ_ONCE(x) (x)
#define CAP_SYS_ADMIN 21
#define FMODE_READ 1
#define DMA_RESV_USAGE_WRITE 1
#define timer_container_of(name, pointer, member) \
	((typeof(name))((char *)(pointer) - offsetof(typeof(*name), member)))
#define msecs_to_jiffies(x) (x)
#define kfree free

static unsigned checks;
#define CHECK(condition) do { assert(condition); ++checks; } while (0)
static const char *fault;
static bool privileged, painter_locked, reservation_locked;
static unsigned fd_attempt;

static bool trip(const char *name)
{
	return fault && !strcmp(fault, name);
}

static bool capable(int cap)
{
	assert(cap == CAP_SYS_ADMIN);
	return privileged;
}

static void *kzalloc(size_t size, int flags)
{
	return trip("alloc") ? NULL : calloc(1, size);
}

/* Track the armed timer independently of the lease. Model expiry before
 * release and expiry racing with the synchronising shutdown.
 */
static unsigned long jiffies = 1234;
struct timer_list {
	void (*callback)(struct timer_list *);
	bool shutdown;
};
static struct timer_list *armed;

static void timer_setup(struct timer_list *t, void (*cb)(struct timer_list *), int flags)
{
	t->callback = cb;
}

static void mod_timer(struct timer_list *t, unsigned long expires)
{
	assert(!armed && !t->shutdown && expires == jiffies + 1000);
	armed = t;
}

static void fire_timer(void)
{
	struct timer_list *t = armed;

	assert(t && !t->shutdown);
	armed = NULL;
	t->callback(t);
}

static void timer_shutdown_sync(struct timer_list *t)
{
	assert(!armed || armed == t);
	if (armed && trip("concurrent-expiry"))
		fire_timer();
	armed = NULL;
	t->shutdown = true;
}

struct dma_fence { unsigned refs; };
struct dma_resv { struct dma_fence *writer; };
static struct dma_fence stub, producer, job;
static struct dma_resv reservation;

static struct dma_fence *dma_fence_get(struct dma_fence *f)
{
	assert(f->refs);
	++f->refs;
	return f;
}

static void dma_fence_put(struct dma_fence *f)
{
	if (f) {
		assert(f->refs > 1);
		--f->refs;
	}
}

static struct dma_fence *dma_fence_get_stub(void)
{
	return dma_fence_get(&stub);
}

static bool dma_resv_trylock(struct dma_resv *r)
{
	assert(r == &reservation && !reservation_locked);
	if (trip("trylock"))
		return false;
	reservation_locked = true;
	return true;
}

static void dma_resv_unlock(struct dma_resv *r)
{
	assert(r == &reservation && reservation_locked);
	reservation_locked = false;
}

static int dma_resv_get_singleton(struct dma_resv *r, int usage, struct dma_fence **f)
{
	assert(r == &reservation && reservation_locked && usage == DMA_RESV_USAGE_WRITE);
	if (trip("writers"))
		return -ENOMEM;
	*f = r->writer ? dma_fence_get(r->writer) : NULL;
	return 0;
}

struct file {
	unsigned refs, f_mode;
	void (*release)(struct file *);
	void *owner;
};
struct module { const char *name; };
struct dma_buf {
	struct file *file;
	struct module *owner;
	struct dma_resv *resv;
	u64 size;
};
struct sync_file {
	struct file *file;
	struct dma_fence *fence;
};

static void get_dma_buf(struct dma_buf *b)
{
	assert(b->file->refs);
	++b->file->refs;
}

static void fput(struct file *file)
{
	assert(file && file->refs);
	if (!--file->refs && file->release)
		file->release(file);
}

static void release_sync_file(struct file *file)
{
	struct sync_file *sync = file->owner;
	dma_fence_put(sync->fence);
	free(sync);
	free(file);
}

static struct sync_file *sync_file_create(struct dma_fence *fence)
{
	if (trip("sync"))
		return NULL;
	struct sync_file *s = calloc(1, sizeof(*s));
	assert(s);
	s->file = calloc(1, sizeof(*s->file));
	assert(s->file);
	s->file->refs = 1;
	s->file->owner = s;
	s->file->release = release_sync_file;
	s->fence = dma_fence_get(fence);
	return s;
}

#define FD_COUNT 16
static bool reserved[FD_COUNT];
static struct file *installed[FD_COUNT];

static int get_unused_fd_flags(int flags)
{
	assert(flags == O_CLOEXEC);
	++fd_attempt;
	if ((trip("fd1") && fd_attempt == 1) || (trip("fd2") && fd_attempt == 2))
		return -EMFILE;
	for (int i = 3; i < FD_COUNT; ++i) {
		if (!reserved[i] && !installed[i]) {
			reserved[i] = true;
			return i;
		}
	}
	return -EMFILE;
}

static void put_unused_fd(int fd)
{
	assert(fd >= 3 && fd < FD_COUNT && reserved[fd]);
	reserved[fd] = false;
}

static void fd_install(int fd, struct file *file)
{
	assert(fd >= 3 && fd < FD_COUNT && reserved[fd] && !installed[fd]);
	reserved[fd] = false;
	installed[fd] = file;
}

static void close_fd(int fd)
{
	fput(installed[fd]);
	installed[fd] = NULL;
}

struct drm_crtc { int unused; };
struct drm_pending_vblank_event { unsigned sent; };
static struct drm_crtc crtc;
static struct drm_pending_vblank_event first, second;

static void evdi_send_vblank(struct drm_crtc *controller, struct drm_pending_vblank_event *event)
{
	assert((controller != NULL) == (event != NULL));
	if (event) {
		assert(controller == &crtc && !event->sent);
		++event->sent;
	}
}

struct drm_format_info { unsigned format, num_planes; };
struct drm_framebuffer {
	const struct drm_format_info *format;
	u64 modifier;
	unsigned width, height, pitches[4], offsets[4], refs;
};
static void drm_framebuffer_get(struct drm_framebuffer *f)
{
	++f->refs;
}
static void drm_framebuffer_put(struct drm_framebuffer *f)
{
	assert(f->refs > 1);
	--f->refs;
}
struct dma_buf_attachment { struct dma_buf *dmabuf; };
struct drm_gem_object { struct dma_buf_attachment *import_attach; size_t size; };
struct evdi_gem_object { struct drm_gem_object base; };
struct evdi_framebuffer { struct drm_framebuffer base; struct evdi_gem_object *obj; };
struct drm_file { int unused; };
struct evdi_shared_capture;
struct evdi_painter {
	bool is_connected, shared_powered;
	struct drm_file *drm_filp;
	struct evdi_framebuffer *scanout_fb;
	struct evdi_shared_capture *shared_capture;
	u64 shared_next_token;
	int num_dirts;
	struct drm_crtc *crtc;
	struct drm_pending_vblank_event *vblank;
};
static void painter_lock(struct evdi_painter *p)
{
	assert(!painter_locked);
	painter_locked = true;
}
static void painter_unlock(struct evdi_painter *p)
{
	assert(painter_locked && !reservation_locked);
	painter_locked = false;
}
struct evdi_device { struct evdi_painter *painter; bool cursor_events_enabled; };
struct drm_device { struct evdi_device *dev_private; };
#include "evdi_shared_capture_impl.inc"

static struct module exporter;
static struct drm_format_info format;
static struct drm_file owner, stranger;
static struct file buffer_file;
static struct dma_buf buffer;
static struct dma_buf_attachment attachment;
static struct evdi_gem_object gem;
static struct evdi_framebuffer fb;
static struct evdi_painter painter;
static struct evdi_device evdi;
static struct drm_device device;

static void setup(void)
{
	fault = NULL;
	privileged = true;
	fd_attempt = 0;
	stub.refs = producer.refs = job.refs = 1;
	reservation.writer = NULL;
	first.sent = second.sent = 0;
	buffer_file = (struct file){.refs = 1, .f_mode = FMODE_READ, .owner = &buffer};
	exporter.name = "amdgpu";
	format = (struct drm_format_info){DRM_FORMAT_XRGB8888, 1};
	buffer = (struct dma_buf){.file = &buffer_file, .owner = &exporter,
		.resv = &reservation, .size = 7680 * 1080};
	attachment.dmabuf = &buffer;
	gem.base = (struct drm_gem_object){.import_attach = &attachment, .size = buffer.size};
	fb = (struct evdi_framebuffer){
		.base = {.format = &format, .width = 1920, .height = 1080,
			 .pitches = {7680}, .refs = 1},
		.obj = &gem,
	};
	painter = (struct evdi_painter){
		.is_connected = true, .shared_powered = true, .drm_filp = &owner,
		.scanout_fb = &fb, .num_dirts = 2, .crtc = &crtc, .vblank = &first,
	};
	evdi = (struct evdi_device){&painter, true};
	device.dev_private = &evdi;
}

static void cleanup(void)
{
	assert(!painter_locked && !reservation_locked && !armed);
	assert(!painter.shared_capture && fb.base.refs == 1);
	for (int i = 0; i < FD_COUNT; ++i) {
		assert(!reserved[i]);
		if (installed[i])
			close_fd(i);
	}
	assert(buffer_file.refs == 1);
	assert(stub.refs == 1 && producer.refs == 1 && job.refs == 1);
}

static struct drm_evdi_acquire_frame request(void)
{
	return (struct drm_evdi_acquire_frame){
		.version = DRM_EVDI_SHARED_CAPTURE_VERSION, .dmabuf_fd = -1, .ready_fence_fd = -1,
	};
}

static struct drm_evdi_acquire_frame acquire(void)
{
	struct drm_evdi_acquire_frame cmd = request();
	struct dma_fence *writer = reservation.writer;

	assert(evdi_painter_acquire_frame_ioctl(&device, &cmd, &owner) == 0);
	assert(cmd.dmabuf_fd >= 3 && cmd.dmabuf_fd < FD_COUNT);
	assert(cmd.ready_fence_fd >= 3 && cmd.ready_fence_fd < FD_COUNT);
	assert(installed[cmd.dmabuf_fd] == &buffer_file && installed[cmd.ready_fence_fd]);
	struct sync_file *sync = installed[cmd.ready_fence_fd]->owner;
	assert(sync->fence == (writer ? writer : &stub));
	assert(reservation.writer == writer && fb.base.refs == 2);
	assert(painter.shared_capture && armed == &painter.shared_capture->timeout);
	assert(!painter.num_dirts && !painter.crtc && !painter.vblank);
	return cmd;
}

static int release(u64 token)
{
	struct drm_evdi_release_frame cmd = {.token = token};
	return evdi_painter_release_frame_ioctl(&device, &cmd, &owner);
}

static void cancel(void)
{
	painter_lock(&painter);
	evdi_shared_capture_cancel(&painter, -ESTALE);
	painter_unlock(&painter);
}

static void check_rejected(struct drm_evdi_acquire_frame cmd, struct drm_file *file, int error)
{
	int dirty = painter.num_dirts;
	u64 token = painter.shared_next_token;
	struct dma_fence *writer = reservation.writer;

	CHECK(evdi_painter_acquire_frame_ioctl(&device, &cmd, file) == error);
	assert(painter.num_dirts == dirty && painter.shared_next_token == token);
	assert(painter.crtc == &crtc && painter.vblank == &first && !first.sent);
	assert(reservation.writer == writer && buffer_file.refs == 1);
	for (int i = 0; i < FD_COUNT; ++i)
		assert(!installed[i]);
	cleanup();
}

static void check_acquisition_failures(void)
{
	const struct { const char *name; int error; } failures[] = {
		{"alloc", -ENOMEM}, {"fd1", -EMFILE}, {"fd2", -EMFILE},
		{"trylock", -EAGAIN}, {"writers", -ENOMEM}, {"sync", -ENOMEM},
	};
	for (unsigned i = 0; i < sizeof(failures) / sizeof(*failures); ++i) {
		setup();
		reservation.writer = &producer;
		fault = failures[i].name;
		check_rejected(request(), &owner, failures[i].error);
	}

	setup();
	check_rejected(request(), &stranger, -EACCES);

#define REJECT(change, error) do { \
		setup(); \
		struct drm_evdi_acquire_frame cmd = request(); \
		change; \
		check_rejected(cmd, &owner, error); \
	} while (0)
	REJECT(cmd.version = 1, -EINVAL);
	REJECT(cmd.version = 3, -EINVAL);
	REJECT(cmd.flags = 1, -EINVAL);
	REJECT(cmd.reserved[0] = 1, -EINVAL);
	REJECT(cmd.reserved[1] = 1, -EINVAL);
	REJECT(privileged = false, -EPERM);
	REJECT(evdi.painter = NULL, -ENODEV);
	REJECT(painter.is_connected = false, -EACCES);
	REJECT(painter.shared_powered = false, -EAGAIN);
	REJECT(painter.num_dirts = 0, -EAGAIN);
	REJECT(painter.scanout_fb = NULL, -EAGAIN);
	REJECT(evdi.cursor_events_enabled = false, -EOPNOTSUPP);
	REJECT(fb.obj = NULL, -EOPNOTSUPP);
	REJECT(gem.base.import_attach = NULL, -EOPNOTSUPP);
	REJECT(buffer.owner = NULL, -EOPNOTSUPP);
	REJECT(exporter.name = "other", -EOPNOTSUPP);
	REJECT(buffer_file.f_mode = 0, -EOPNOTSUPP);
	REJECT(fb.base.modifier = 1, -EOPNOTSUPP);
	REJECT(format.num_planes = 2, -EOPNOTSUPP);
	REJECT(format.format = DRM_FORMAT_ARGB8888, -EOPNOTSUPP);
	REJECT(fb.base.width = 1919, -EOPNOTSUPP);
	REJECT(fb.base.height = 1081, -EOPNOTSUPP);
	REJECT(fb.base.offsets[0] = 4, -EOPNOTSUPP);
	REJECT(fb.base.pitches[0] = 7676, -EOPNOTSUPP);
	REJECT(fb.base.pitches[0] = 7682, -EOPNOTSUPP);
	REJECT(fb.base.pitches[0] = 8196, -EOPNOTSUPP);
	REJECT(gem.base.size--, -EINVAL);
	REJECT(gem.base.size = buffer.size = 7680 * 1080 - 1, -EINVAL);
	REJECT(gem.base.size = buffer.size = 7680 * 1088 + 65536, -EINVAL);
	REJECT(painter.shared_next_token = U64_MAX, -EOVERFLOW);
#undef REJECT
}

static void check_release(void)
{
	setup();
	reservation.writer = &producer;
	fb.base.pitches[0] = 8192;
	gem.base.size = buffer.size = 8192 * 1088;
	struct drm_evdi_acquire_frame cmd = acquire();
	CHECK(cmd.version == 2 && cmd.token == 1 && cmd.width == 1920 && cmd.height == 1080);
	CHECK(cmd.pitch == 8192 && cmd.format == DRM_FORMAT_XRGB8888 &&
	      !cmd.offset && !cmd.modifier && cmd.size == buffer.size);
	CHECK(buffer_file.refs == 2 && producer.refs == 2 && !first.sent);

	struct drm_evdi_acquire_frame next = request();
	CHECK(evdi_painter_acquire_frame_ioctl(&device, &next, &owner) == -EBUSY);
	struct drm_evdi_release_frame rel = {.token = cmd.token};
	CHECK(evdi_painter_release_frame_ioctl(&device, &rel, &stranger) == -EACCES);
	CHECK(release(0) == -EINVAL);
	CHECK(release(cmd.token + 1) == -ESTALE);
	rel.flags = 1;
	CHECK(evdi_painter_release_frame_ioctl(&device, &rel, &owner) == -EINVAL);
	rel.flags = 0;
	rel.reserved = 1;
	CHECK(evdi_painter_release_frame_ioctl(&device, &rel, &owner) == -EINVAL);
	CHECK(painter.shared_capture && armed && !first.sent);

	/* The original reservation may now carry a GPU job. The sync_file must
	 * still describe the original producer and ACK must leave the job alone.
	 */
	reservation.writer = &job;
	struct sync_file *sync = installed[cmd.ready_fence_fd]->owner;
	CHECK(sync->fence == &producer);
	painter.num_dirts = 1;
	painter.crtc = &crtc;
	painter.vblank = &second;
	CHECK(release(cmd.token) == 0);
	CHECK(first.sent == 1 && !second.sent && !armed && !painter.shared_capture);
	CHECK(reservation.writer == &job && painter.num_dirts == 1 &&
	      painter.vblank == &second && painter.crtc == &crtc);
	CHECK(release(cmd.token) == -ESTALE);
	next = acquire();
	CHECK(next.token == cmd.token + 1 && buffer_file.refs == 3);
	CHECK(release(cmd.token) == -ESTALE && !second.sent);
	close_fd(next.dmabuf_fd);
	close_fd(next.ready_fence_fd);
	CHECK(release(next.token) == 0 && second.sent == 1);
	cleanup();

	setup();
	painter.crtc = NULL;
	painter.vblank = NULL;
	cmd = acquire();
	CHECK(release(cmd.token) == 0 && !first.sent && !second.sent);
	cleanup();
}

static void check_retirement(void)
{
	setup();
	struct drm_evdi_acquire_frame cmd = acquire();
	/* The atomic VT callback invalidates without taking the mutex. */
	painter.shared_powered = false;
	CHECK(release(cmd.token) == -ESTALE);
	CHECK(first.sent == 1 && !armed && !painter.shared_capture);
	cleanup();

	setup();
	cmd = acquire();
	fire_timer();
	CHECK(first.sent == 1 && painter.shared_capture->lease_error == -ETIMEDOUT);
	struct drm_evdi_acquire_frame next = request();
	CHECK(evdi_painter_acquire_frame_ioctl(&device, &next, &owner) == -EBUSY);
	CHECK(release(cmd.token) == -ESTALE && !painter.shared_capture);
	CHECK(release(cmd.token) == -ESTALE);
	CHECK(first.sent == 1 && buffer_file.refs == 2 && !reservation.writer);
	cleanup();

	/* Expiry wins even if the timer completes during RELEASE. */
	setup();
	cmd = acquire();
	fault = "concurrent-expiry";
	CHECK(release(cmd.token) == -ESTALE);
	CHECK(first.sent == 1 && !painter.shared_capture);
	cleanup();

	/* A retained descriptor or outstanding GPU job at disconnect must
	 * neither delay the ACK nor modify the reservation on cancellation.
	 */
	setup();
	cmd = acquire();
	reservation.writer = &job;
	painter.num_dirts = 1;
	painter.crtc = &crtc;
	painter.vblank = &second;
	cancel();
	cancel();
	CHECK(first.sent == 1 && !second.sent && buffer_file.refs == 2);
	CHECK(painter.num_dirts == 1 && painter.vblank == &second && painter.crtc == &crtc);
	CHECK(reservation.writer == &job && release(cmd.token) == -ESTALE);
	cleanup();

	setup();
	cmd = acquire();
	close_fd(cmd.dmabuf_fd);
	close_fd(cmd.ready_fence_fd);
	fire_timer();
	cancel();
	CHECK(first.sent == 1 && !painter.shared_capture && buffer_file.refs == 1);
	cleanup();
}

int main(void)
{
	_Static_assert(DRM_EVDI_SHARED_CAPTURE_VERSION == 2, "shared capture ABI");
	_Static_assert(sizeof(struct drm_evdi_acquire_frame) == 80, "acquire ABI");
	_Static_assert(sizeof(struct drm_evdi_release_frame) == 16, "release ABI");
	_Static_assert(offsetof(struct drm_evdi_acquire_frame, offset) == 32, "offset ABI");
	_Static_assert(offsetof(struct drm_evdi_acquire_frame, token) == 56, "token ABI");
	_Static_assert(DRM_IOCTL_EVDI_ACQUIRE_FRAME == 0xc0506445UL, "acquire ioctl");
	_Static_assert(DRM_IOCTL_EVDI_RELEASE_FRAME == 0xc0106446UL, "release ioctl");
	check_acquisition_failures();
	check_release();
	check_retirement();
	printf("{\"passed\":true,\"checks\":%u,\"shared_capture_abi\":%u,"
	       "\"scope\":\"Actual ioctls with simulated kernel primitives. GPU synchronisation untested.\"}\n",
	       checks, (unsigned)DRM_EVDI_SHARED_CAPTURE_VERSION);
	return 0;
}
