#include <stdint.h>
#include <stdlib.h>
#include <string.h>

typedef struct { uint64_t offset, length, gpa; } Span;
typedef struct { uint64_t count, bytes, unique; } Summary;
typedef struct {
    const char *cursor, *end, *pending;
    char *header;
    size_t written;
    Span *spans, *owned;
    size_t count, owned_count, capacity;
    Summary *layers;
    size_t layer_count, layer_capacity;
    int missing_gpa;
} Parser;

static char peek(Parser *parser) {
    while (parser->cursor < parser->end) {
        char ch = *parser->cursor;
        if (ch != ' ' && ch != '\t' && ch != '\r' && ch != '\n') return ch;
        ++parser->cursor;
    }
    return 0;
}

static int take(Parser *parser, char ch) {
    if (peek(parser) != ch) return 0;
    ++parser->cursor;
    return 1;
}

static int string(Parser *parser, int key) {
    if (!take(parser, '"')) return 0;
    while (parser->cursor < parser->end) {
        char ch = *parser->cursor++;
        if (ch == '"') return 1;
        if (ch == '\\') {
            if (key || parser->cursor == parser->end) return 0;
            ++parser->cursor;
        }
    }
    return 0;
}

static int number(Parser *parser, uint64_t *result) {
    char first = peek(parser);
    if (first < '0' || first > '9') return 0;
    uint64_t value = 0;
    do {
        unsigned digit = *parser->cursor++ - '0';
        if (value > (UINT64_MAX - digit) / 10) return 0;
        value = value * 10 + digit;
    } while (first != '0' && parser->cursor < parser->end &&
             *parser->cursor >= '0' && *parser->cursor <= '9');
    *result = value;
    return 1;
}

static int compare(const void *left, const void *right) {
    const Span *first = left, *second = right;
    if (first->offset != second->offset) return first->offset < second->offset ? -1 : 1;
    if (first->length != second->length) return first->length < second->length ? -1 : 1;
    return (first->gpa > second->gpa) - (first->gpa < second->gpa);
}

static void sort_spans(Span *runs, size_t count) {
    for (size_t index = 1; index < count; ++index) {
        if (compare(runs + index - 1, runs + index) > 0) {
            qsort(runs, count, sizeof(Span), compare);
            return;
        }
    }
}

static int parse_span(Parser *parser, Span *span, int live) {
    if (!take(parser, '{')) return 0;
    unsigned seen = 0;
    span->gpa = 0;
    do {
        if (!take(parser, '"')) return 0;
        const char *key = parser->cursor;
        if (parser->end - key < 7) return 0;
        unsigned bit;
        uint64_t *field;
        if (!memcmp(key, "offset\"", 7)) {
            bit = 1; field = &span->offset;
        } else if (!memcmp(key, "length\"", 7)) {
            bit = 2; field = &span->length;
        } else if (!memcmp(key, "gpa\"", 4)) {
            bit = 4; field = &span->gpa;
        } else return 0;
        parser->cursor += bit == 4 ? 4 : 7;
        if ((seen & bit) || !take(parser, ':') || !number(parser, field)) return 0;
        seen |= bit;
    } while (take(parser, ','));
    if (live && !(seen & 4)) parser->missing_gpa = 1;
    return take(parser, '}') && (seen & 3) == 3 && span->length &&
           span->length <= UINT64_MAX - span->offset;
}

static void copy_header(Parser *parser) {
    size_t size = parser->cursor - parser->pending;
    memcpy(parser->header + parser->written, parser->pending, size);
    parser->written += size;
    parser->pending = parser->cursor;
}

static int ranges(Parser *parser, Summary *summary) {
    if (!take(parser, '[')) return 0;
    copy_header(parser);
    if (peek(parser) != ']') {
        do {
            if (parser->count == parser->capacity) return 0;
            Span *span = &parser->spans[parser->count++];
            if (!parse_span(parser, span, 1) || span->length > UINT64_MAX - summary->bytes) return 0;
            summary->bytes += span->length;
            ++summary->count;
        } while (take(parser, ','));
    }
    parser->pending = parser->cursor;
    return take(parser, ']');
}

static int object(Parser *parser, int root) {
    if (!take(parser, '{')) return 0;
    size_t start = parser->count;
    Summary summary = {0};
    int found = 0, external = 0, seen_path = 0;
    if (peek(parser) != '}') do {
        peek(parser);
        const char *key = parser->cursor;
        if (!string(parser, 1)) return 0;
        size_t size = parser->cursor - key;
        if (!take(parser, ':')) return 0;
        if (root && size == 8 && !memcmp(key, "\"layers\"", 8)) {
            if (found++ || !take(parser, '[')) return 0;
            if (peek(parser) != ']') do {
                if (!object(parser, 0)) return 0;
            } while (take(parser, ','));
            if (!take(parser, ']')) return 0;
        } else if (!root && size == 8 && !memcmp(key, "\"ranges\"", 8)) {
            if (found++ || !ranges(parser, &summary)) return 0;
        } else if (!root && size == 17 && !memcmp(key, "\"pending_reclaim\"", 17)) {
            if (!take(parser, '[')) return 0;
            if (peek(parser) != ']') do {
                Span pending;
                if (!parse_span(parser, &pending, 0)) return 0;
            } while (take(parser, ','));
            if (!take(parser, ']')) return 0;
        } else {
            char ch = peek(parser);
            if (!root && size == 15 && !memcmp(key, "\"external_path\"", 15)) {
                if (seen_path++) return 0;
                external = ch != 'n';
            }
            if (ch == '"') {
                if (!string(parser, 0)) return 0;
            } else {
                while (parser->cursor < parser->end && *parser->cursor != ',' && *parser->cursor != '}') {
                    if (*parser->cursor == '[' || *parser->cursor == '{' || *parser->cursor == '"') return 0;
                    ++parser->cursor;
                }
            }
        }
    } while (take(parser, ','));
    if (!take(parser, '}')) return 0;
    if (root) return found;
    if (parser->layer_count == parser->layer_capacity) return 0;
    Span *runs = parser->spans + start;
    sort_spans(runs, summary.count);
    for (size_t index = 0; index < summary.count; ++index) {
        if (index + 1 == summary.count || runs[index].offset != runs[index+1].offset)
            runs[summary.unique++] = runs[index];
    }
    parser->count = start + summary.unique;
    parser->layers[parser->layer_count++] = summary;
    if (!external && summary.unique) {
        memcpy(parser->owned + parser->owned_count, runs, summary.unique * sizeof(Span));
        parser->owned_count += summary.unique;
    }
    return 1;
}

int lineage_index_v1(const char *data, size_t size, char *header, Span *spans,
                     Summary *layers, size_t layer_capacity, uint64_t *result) {
    Parser parser = {.cursor=data, .pending=data, .end=data+size, .header=header,
                     .spans=spans, .capacity=size/20, .layers=layers, .layer_capacity=layer_capacity};
    parser.owned = calloc(parser.capacity + 1, sizeof(Span));
    if (!parser.owned) return 0;
    if (!object(&parser, 1) || peek(&parser) || parser.cursor != parser.end) {
        free(parser.owned);
        return 0;
    }
    copy_header(&parser);
    if (parser.layer_count > 1) sort_spans(parser.owned, parser.owned_count);
    uint64_t total = 0, end = 0;
    for (size_t index = 0; index < parser.owned_count; ++index) {
        Span span = parser.owned[index];
        uint64_t stop = span.offset + span.length;
        if (stop > end) {
            total += stop - (span.offset > end ? span.offset : end);
            end = stop;
        }
    }
    free(parser.owned);
    result[0] = parser.written;
    result[1] = parser.count;
    result[2] = parser.layer_count;
    result[3] = total;
    result[4] = parser.missing_gpa;
    return 1;
}
