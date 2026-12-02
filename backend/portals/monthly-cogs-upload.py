"""Monthly COGS Upload: the monthly COGS workbook is read directly (see cogs_workbook.py)."""
import cogs_workbook


def read_file(file_storage, ctx):
    return cogs_workbook.read_upload(file_storage, ctx)
