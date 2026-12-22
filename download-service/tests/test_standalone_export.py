"""standalone Excel 表头必须等于字段对比.xlsx 第二列（= FIELD_MAP）。"""
from pathlib import Path

from transfer.transform import FIELD_MAP
from batch.export import document_to_src_row, transform_row


class _Doc:
    def __init__(self):
        self.document_id = "doc-1"
        self.title = "Hello"
        self.content = "body text " * 40
        self.url = "https://example.com/a"
        self.source = "news"
        self.author_name = "alice"
        self.language = "en"
        self.country = "us"
        self.sentiment = "positive"
        self.reach = 12
        self.match_keywords = "kw"
        self.published_at = None
        self.raw_payload = {
            "document_id": "doc-1",
            "title": "Hello",
            "match_sentence": "hit",
            "author_handle": "alice",
        }


def test_field_map_matches_excel_column2_if_present():
    xlsx = Path(r"d:\WeChat\download\xwechat_files\wxid_7oje4699k45322_e722\msg\file\2026-09\字段对比.xlsx")
    headers = [c for c, _, _ in FIELD_MAP]
    assert headers[0] == "Date"
    assert headers[1] == "Headline"
    assert headers[-1] == "Document ID"
    assert len(headers) == 51
    if xlsx.exists():
        import openpyxl

        ws = openpyxl.load_workbook(xlsx, data_only=True).active
        col2 = [r[1].value for r in ws.iter_rows(min_row=1, max_row=55) if r[1].value]
        assert col2 == headers


def test_transform_row_uses_second_column_headers():
    src = document_to_src_row(_Doc())
    out = transform_row(src, input_name="demo")
    assert set(out.keys()) == {c for c, _, _ in FIELD_MAP}
    assert out["Headline"] == "Hello"
    assert out["URL"] == "https://example.com/a"
    assert out["Hit Sentence"] == "hit"
    assert out["Input Name"] == "demo"
    assert out["Document ID"] == "doc-1"


def test_streamed_export_keeps_headers_rows_and_cross_task_deduplication(tmp_path, monkeypatch):
    import openpyxl
    from batch import export

    consumed = []

    def documents(task_id):
        for index in range(250):
            doc = _Doc()
            doc.document_id = f"doc-{index}"
            doc.raw_payload["document_id"] = doc.document_id
            consumed.append(doc.document_id)
            yield doc

    workbook = openpyxl.Workbook

    def create_workbook(**kwargs):
        assert len(consumed) == 99
        assert kwargs["write_only"] is True
        return workbook(**kwargs)

    monkeypatch.setattr(export, "iter_task_documents", documents)
    monkeypatch.setattr(export.openpyxl, "Workbook", create_workbook)
    output = tmp_path / "result.xlsx"
    assert export.write_merged_excel(["task1", "task2"], output, input_name="event") == 250
    result = openpyxl.load_workbook(output, read_only=True)
    try:
        rows = list(result.active.values)
    finally:
        result.close()
    assert rows[0] == tuple(column for column, _, _ in FIELD_MAP)
    assert len(rows) == 251
    assert rows[1][-1] == "doc-0"
    assert rows[-1][-1] == "doc-249"
    assert not output.with_suffix(".tmp.xlsx").exists()


def test_streamed_export_does_not_create_empty_workbook(tmp_path, monkeypatch):
    from batch import export

    monkeypatch.setattr(export, "iter_task_documents", lambda task_id: iter(()))
    output = tmp_path / "empty.xlsx"
    assert export.write_merged_excel(["empty"], output, input_name="event") == 0
    assert not output.exists()


def test_failed_streamed_export_preserves_previous_file(tmp_path, monkeypatch):
    import pytest
    from batch import export

    def documents(task_id):
        for index in range(120):
            doc = _Doc()
            doc.document_id = str(index)
            yield doc
        raise RuntimeError("Read failed")

    monkeypatch.setattr(export, "iter_task_documents", documents)
    output = tmp_path / "result.xlsx"
    output.write_bytes(b"previous export")
    with pytest.raises(RuntimeError, match="Read failed"):
        export.write_merged_excel(["task"], output, input_name="event")
    assert output.read_bytes() == b"previous export"
    assert not output.with_suffix(".tmp.xlsx").exists()
