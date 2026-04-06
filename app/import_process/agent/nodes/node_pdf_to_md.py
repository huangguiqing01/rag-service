import os
import shutil
import sys
import time
import zipfile
from pathlib import Path

import requests

from app.conf.mineru_config import mineru_config
from app.core.logger import logger
from app.import_process.agent.state import ImportGraphState, create_default_state
from app.utils.task_utils import add_running_task, add_done_task


def validate_path(state):
    """
    进行路径校验
    pdf_path失效，直接异常处理
    local_dir没有，给予默认值
    :param state:
    :return:
    """
    logger.debug(f">>>【validate_path】在md转pdf下，开始进行文件格式校验")
    pdf_path = state["pdf_path"]
    local_dir = state["local_dir"]
    if not pdf_path:
        logger.error("【validate_path】发现没有解析文件，无法进行下一步")
        raise ValueError("【validate_path】发现没有解析文件，无法进行下一步")
    if not local_dir:
        local_dir = PROJECT_ROOT / "output"
        logger.info(f"【validate_path】发现local_dir没有默认值，给予默认值{local_dir}")

    pdf_path_obj = Path(pdf_path)
    local_dir_obj = Path(local_dir)

    if not pdf_path_obj.exists():
        logger.error("【validate_path】发现pdf不存在")
        raise FileNotFoundError("【validate_path】发现pdf不存在")
    if not local_dir_obj.exists():
        logger.info("【validate_path】发现local_dir不存在，创建对应文件夹")
        local_dir_obj.mkdir(parents=True, exist_ok=True)

    return pdf_path_obj,local_dir_obj

def upload_and_poll(pdf_path_obj)->str:
    """
    将pdf使用minerU解析，并且获取md对应的url下载地址
    :param pdf_path_obj:上传解析pdf文件的path对象
    :return:str->url，minerU解析后md文件的zip压缩包的下载地址
    """
    token = mineru_config.api_key
    url = f"{mineru_config.base_url}/file-urls/batch"
    header = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}"
    }
    data = {
        "files": [
            {"name": pdf_path_obj.name}
        ],
        "model_version": "vlm"
    }
    response = requests.post(url, headers=header, json=data)
    print(f"response信息:{response}")
    if response.status_code != 200 or response.json()["code"] != 0:
        logger.error("【upload_and_poll】请求minerU解析接口失败，请检查输入文件路径是否正确")
        raise RuntimeError("【upload_and_poll】请求minerU解析接口失败，请检查输入文件路径是否正确")
    upload_url = response.json()["data"]["file_urls"][0]
    batch_id = response.json()["data"]["batch_id"]
    http_session = requests.Session()
    # 禁止走代理，保证请求的http头传输的信息干净，不参杂其它信息
    http_session.trust_env = False
    try:
        with open(pdf_path_obj, "rb") as f:
            file_data = f.read()
        upload_response = http_session.put(upload_url, data=file_data)
        if upload_response.status_code != 200:
            logger.error("【upload_and_poll】上传文件到minerU失败，请检查输入文件路径是否正确")
            raise RuntimeError("【upload_and_poll】上传文件到minerU失败，请检查输入文件路径是否正确")
    except Exception as e:
        logger.error(f"【upload_and_poll】上传文件到minerU失败，请检查输入文件路径是否正确，错误信息：{e}")
    finally:
        http_session.close()

    url = f"{mineru_config.base_url}/extract-results/batch/{batch_id}"
    # minerU官方文档上，1s解析1页pdf，设置为600s，最多解析600页pdf
    timeout_seconds = 600
    # 间隔时间
    poll_interval = 3
    # 开始时间
    start_time = time.time()

    while True:
        if time.time() - start_time > timeout_seconds:
            logger.error("【upload_and_poll】请求minerU接口超时，请检查输入文件路径是否正确")
            raise TimeoutError("【upload_and_poll】请求minerU接口超时，请检查输入文件路径是否正确")
        res = requests.get(url, headers=header)
        if res.status_code != 200:
            if 500 <= res.status_code < 600:
                time.sleep(poll_interval)
                continue
            raise RuntimeError(f"【upload_and_poll】请求minerU解析接口失败，返回的状态码：{res.status_code}")

        json_data = res.json()
        if json_data["code"] != 0:
            raise RuntimeError(f"【upload_and_poll】请求minerU解析接口失败，返回的错误信息：{json_data['msg']}")

        extract_result = json_data["data"]["extract_result"][0]
        if extract_result["state"] == 'done':
            full_zip_url = extract_result["full_zip_url"]
            logger.info(f"已经完成了pdf的解析，耗时{time.time() - start_time}s，解析结果：{full_zip_url}")
            return full_zip_url
        else:
            time.sleep(poll_interval)



def download_and_extract(zip_url, local_dir_obj,stem)->str:
    """
    下载指定的md.zip文件，并且解压，返回解压后的md文件的地址
    :param zip_url:要下载的地址
    :param local_dir_obj:存储的文件夹
    :param stem:pdf的文件名字
    :return:返回md文件地址
    """
    response = requests.get(zip_url)
    if response.status_code != 200:
        logger.error("【download_and_extract】下载文件失败，请检查输入文件路径是否正确")
        raise RuntimeError("【download_and_extract】下载文件失败，请检查输入文件路径是否正确")
    zip_save_path = local_dir_obj / f"{stem}_result.zip"
    with open(zip_save_path,"wb") as f:
        f.write(response.content)
    logger.info(f"【download_and_extract】下载文件成功，保存位置：{zip_save_path}")
    extract_target_dir = local_dir_obj / stem
    if extract_target_dir.exists():
        shutil.rmtree(extract_target_dir)
    extract_target_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_save_path,"r") as zip_file_object:
        zip_file_object.extractall(extract_target_dir)
    md_file_list = list(extract_target_dir.glob("*.md"))

    if not md_file_list:
        logger.error("【download_and_extract】没有找到md文件")
        raise RuntimeError("【download_and_extract】没有找到md文件")

    target_md_file = None
    for md_file in md_file_list:
        if md_file.stem == stem + '.md':
            target_md_file = md_file
            break
    if not target_md_file:
        for md_file in md_file_list:
            if md_file.name.lower() == 'full.md':
                target_md_file = md_file
                break
    if not target_md_file:
        target_md_file = md_file_list[0]

    if target_md_file.stem != stem:
        target_md_file = target_md_file.rename(target_md_file.with_name(f'{stem}.md'))

    final_md_path = str(target_md_file.resolve())
    logger.info(f"【download_and_extract】完成md解压，最终存储md路径为：{final_md_path}")
    return final_md_path



def node_pdf_to_md(state: ImportGraphState) -> ImportGraphState:
    """
    节点: PDF转Markdown (node_pdf_to_md)
    为什么叫这个名字: 核心任务是将 PDF 非结构化数据转换为 Markdown 结构化数据。
    未来要实现:
    1. 调用 MinerU (magic-pdf) 工具。
    2. 将 PDF 转换成 Markdown 格式。
    3. 将结果保存到 state["md_content"]。
    """

    function_name = sys._getframe().f_code.co_name
    logger.info(f">>> [Stub] 执行节点: {sys._getframe().f_code.co_name}")
    add_running_task(state["task_id"], function_name)

    try:
        pdf_path_obj,local_dir_obj = validate_path(state)
        zip_url = upload_and_poll(pdf_path_obj)
        md_path = download_and_extract(zip_url,local_dir_obj,pdf_path_obj.stem)

        state["md_path"] = md_path
        state["local_dir"] = str(local_dir_obj)
        with open(md_path,"r",encoding="utf-8") as f:
            state["md_content"] = f.read()

    except Exception as e:
        logger.error(f">>>[{function_name}]使用minerU解析发生了异常，异常信息: {e}")
        raise
    finally:
        logger.info(f">>>[{function_name}]结束了: {sys._getframe().f_code.co_name}")
        add_done_task(state["task_id"], function_name)

    return state

if __name__ == "__main__":

    # 单元测试：验证PDF转MD全流程
    logger.info("===== 开始node_pdf_to_md节点单元测试 =====")

    from app.utils.path_util import PROJECT_ROOT
    logger.info(f"测试获取根地址：{PROJECT_ROOT}")

    test_pdf_name = os.path.join("doc", "hak180产品安全手册.pdf")
    test_pdf_path = os.path.join(PROJECT_ROOT, test_pdf_name)

    # 构造测试状态
    test_state = create_default_state(
        task_id="test_pdf2md_task_002",
        pdf_path=test_pdf_path,
        local_dir=os.path.join(PROJECT_ROOT, "output")
    )

    node_pdf_to_md(test_state)

    logger.info("===== 结束node_pdf_to_md节点单元测试 =====")