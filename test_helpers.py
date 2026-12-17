import html


def search_response(results):
    markup = "".join(
        '<a class="result-link" href="{}">{}</a><td class="result-snippet">{}</td>'.format(
            html.escape(result["url"], quote=True),
            html.escape(result.get("title", "Result")),
            html.escape(result.get("snippet", "")),
        )
        for result in results
    )
    return markup.encode(), "utf-8"
