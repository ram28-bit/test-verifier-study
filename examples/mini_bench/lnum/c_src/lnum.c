/* lnum - number the lines of files (or stdin), restarting at 1 for every file.
 *
 *   usage: lnum [-b] [-c] [-z] [--] [FILE...]
 *     -b  do not number empty lines
 *     -c  print a 32-bit rolling checksum of all input bytes to stderr
 *     -z  lines are terminated by NUL instead of newline
 *   Exit status: 0 ok, 1 if any file could not be read, 2 on invalid option.
 */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

struct opts {
    int skip_blank;
    int checksum;
    int nul;
};

static int read_all(FILE *fp, unsigned char **buf, size_t *len) {
    size_t cap = 4096, n = 0, r;
    unsigned char *b = malloc(cap);
    if (!b) return -1;
    while ((r = fread(b + n, 1, cap - n, fp)) > 0) {
        n += r;
        if (n == cap) {
            unsigned char *t = realloc(b, cap * 2);
            if (!t) { free(b); return -1; }
            b = t;
            cap *= 2;
        }
    }
    if (ferror(fp)) { free(b); return -1; }
    *buf = b;
    *len = n;
    return 0;
}

static void number_lines(const unsigned char *data, size_t len, const struct opts *o, unsigned long *n) {
    unsigned char term = o->nul ? 0 : '\n';
    size_t pos = 0;
    while (pos < len) {
        const unsigned char *p = memchr(data + pos, term, len - pos);
        size_t linelen = p ? (size_t)(p - (data + pos)) : len - pos;
        if (o->skip_blank && linelen == 0) {
            fputs("      \t", stdout);
        } else {
            (*n)++;
            printf("%6lu\t", *n);
        }
        fwrite(data + pos, 1, linelen, stdout);
        if (p) fputc(term, stdout);
        pos += linelen + (p ? 1 : 0);
    }
}

int main(int argc, char **argv) {
    struct opts o = {0, 0, 0};
    int parsing_opts = 1, i, status = 0, nfiles = 0;
    uint32_t sum = 0;
    unsigned long count = 0;
    char **files = calloc((size_t)argc + 1, sizeof *files);

    for (i = 1; i < argc; i++) {
        const char *a = argv[i];
        if (parsing_opts && strcmp(a, "--") == 0) { parsing_opts = 0; continue; }
        if (parsing_opts && a[0] == '-' && a[1] != '\0') {
            if (strcmp(a, "-b") == 0) o.skip_blank = 1;
            else if (strcmp(a, "-c") == 0) o.checksum = 1;
            else if (strcmp(a, "-z") == 0) o.nul = 1;
            else { fprintf(stderr, "lnum: invalid option\n"); return 2; }
            continue;
        }
        files[nfiles++] = argv[i];
    }
    if (nfiles == 0) files[nfiles++] = "-";

    for (i = 0; i < nfiles; i++) {
        unsigned char *data = NULL;
        size_t len = 0;
        if (strcmp(files[i], "-") == 0) {
            if (read_all(stdin, &data, &len) != 0) { data = NULL; len = 0; }
        } else {
            FILE *fp = fopen(files[i], "rb");
            if (!fp || read_all(fp, &data, &len) != 0) {
                fprintf(stderr, "lnum: %s: cannot open\n", files[i]);
                status = 1;
                if (fp) fclose(fp);
                continue;
            }
            fclose(fp);
        }
        number_lines(data, len, &o, &count);
        if (o.checksum) {
            size_t k;
            for (k = 0; k < len; k++) sum = sum * 31u + data[k];
        }
        free(data);
        count = 0; /* numbering restarts for the next file */
    }
    if (o.checksum) fprintf(stderr, "checksum: %u\n", (unsigned)sum);
    fflush(stdout);
    free(files);
    return status;
}
