/* eo1-seed-credit: feed a saved random seed to the kernel RNG *with credit* (RNDADDENTROPY), so the entropy
 * pool is initialised at once in the initramfs instead of ~2 s later (systemd-random-seed waited for it).
 * The seed (512 bytes, state/random-seed on the boot partition) is refreshed at every boot by eo1-seed.service.
 * Static binary for the initramfs; built in the armhf build container by finalize.sh.
 *   eo1-seed-credit /path/to/seed
 */
#include <fcntl.h>
#include <linux/random.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>

int main(int argc, char **argv)
{
	struct {
		struct rand_pool_info hdr;
		unsigned char data[512];
	} pool;
	int fd, rfd;
	ssize_t n;

	if (argc != 2) {
		fprintf(stderr, "usage: %s seedfile\n", argv[0]);
		return 2;
	}
	fd = open(argv[1], O_RDONLY);
	if (fd < 0) {
		perror(argv[1]);
		return 1;
	}
	n = read(fd, pool.data, sizeof(pool.data));
	close(fd);
	if (n < 64) {
		fprintf(stderr, "seed too short (%zd bytes)\n", n);
		return 1;
	}
	pool.hdr.entropy_count = (int)n * 8;
	pool.hdr.buf_size = (int)n;
	rfd = open("/dev/urandom", O_WRONLY);
	if (rfd < 0) {
		perror("/dev/urandom");
		return 1;
	}
	if (ioctl(rfd, RNDADDENTROPY, &pool.hdr) < 0) {
		perror("RNDADDENTROPY");
		close(rfd);
		return 1;
	}
	close(rfd);
	printf("credited %zd bytes of entropy\n", n);
	return 0;
}
