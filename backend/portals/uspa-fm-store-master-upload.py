import store_master_workbook


def read_file(file_storage, ctx):
    return store_master_workbook.read_upload(file_storage, ctx)
