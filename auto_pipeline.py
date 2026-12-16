"""Script de automação do MedStudy Automator.

Percorre TODAS as UCs conhecidas (AVAILABLE_UCS, centralizado em core/sheets_sync.py),
detecta aulas novas via pasta local do Google Drive (core/drive_sync.py) e processa
cada uma que ainda não foi concluída com SUCESSO (core/orchestrator.py), sem
intervenção manual - pensado pra rodar sozinho via Tarefa Agendada do Windows.

Cada aula é isolada: se uma falhar, o script loga o erro e continua para as
próximas. No final, imprime um resumo com quantas aulas novas foram encontradas,
quantas deram certo e quantas falharam (com o motivo de cada falha).

Uso manual: venv\\Scripts\\python.exe auto_pipeline.py

Pra testar/reprocessar só algumas UCs sem esperar a varredura completa das 13
(útil em teste manual - as execuções agendadas continuam sempre olhando todas,
pra não perder aula nova em qualquer UC), define PIPELINE_ONLY_UCS com uma
lista separada por vírgula antes de rodar, ex.:
  set PIPELINE_ONLY_UCS=UC16,UC17 && venv\\Scripts\\python.exe auto_pipeline.py
"""
import os
import sys
from pathlib import Path

from core.sheets_sync import AVAILABLE_UCS
from core.drive_sync import drive_sync
from core.notebooklm_client import notebooklm_client
from core.orchestrator import orchestrator
from database.db import db_manager
from utils.logger import logger
from utils.notify import send_notification, is_configured
from utils.runlock import RunLock


def run() -> int:
    logger.info("=" * 70)
    logger.info("Iniciando execução automática do pipeline MedStudy Automator")
    logger.info("=" * 70)

    # Checagem prévia: confere se a sessão do NotebookLM CLI está válida DE
    # VERDADE antes de tocar em qualquer aula. Sem isso, uma autenticação
    # expirada só era descoberta no meio do processamento (depois de já ter
    # gasto tempo com outras etapas) - agora falha rápido e visível de cara.
    logger.info("Verificando autenticação do NotebookLM CLI antes de começar...")
    auth_check = notebooklm_client.check_auth()
    if not auth_check["success"]:
        logger.error("=" * 70)
        logger.error("⚠️  ALERTA: Sessão do NotebookLM CLI inválida/expirada - abortando ANTES de")
        logger.error("⚠️  processar qualquer aula (checagem prévia falhou).")
        logger.error(f"⚠️  Detalhe: {auth_check['error']}")
        logger.error("⚠️  Rode 'notebooklm login' manualmente para reautenticar, depois rode")
        logger.error("⚠️  este script de novo.")
        logger.error("=" * 70)
        return 1
    logger.info("Autenticação do NotebookLM CLI OK - prosseguindo com o processamento.")

    # Stop por orçamento do Gemini ANTES de começar: se a cota diária gratuita
    # (GEMINI_FREE_TIER_DAILY_LIMIT, 20/dia) já foi atingida, não adianta iniciar
    # a noite - cada aula falharia logo na primeira chamada real (a transcrição).
    # Melhor abortar na hora, com aviso claro, do que queimar NotebookLM/Drive e
    # o tempo da execução em tentativas que vão cair todas na mesma exceção.
    from core.multimodal_processor import GEMINI_FREE_TIER_DAILY_LIMIT
    gemini_used = db_manager.get_gemini_request_count_today()
    if gemini_used >= GEMINI_FREE_TIER_DAILY_LIMIT:
        logger.error("=" * 70)
        logger.error(f"⚠️  ORÇAMENTO DIÁRIO DO GEMINI ATINGIDO: {gemini_used}/{GEMINI_FREE_TIER_DAILY_LIMIT} chamadas já usadas hoje.")
        logger.error("⚠️  Abortando ANTES de processar qualquer aula - todas as transcrições falhariam.")
        logger.error("⚠️  A cota gratuita é por dia UTC; volta amanhã, ou configure um plano/chave com cota maior.")
        logger.error("=" * 70)
        return 1

    # Lock de execução única: garante que só UMA rodada processe aulas por vez
    # (ex.: tarefa agendada + execução manual ao mesmo tempo). Quem perder o lock
    # aborta aqui, sem processar nada e sem gerar pushes duplicados. Se um
    # processo anterior morreu e deixou o lock pra trás, o RunLock considera
    # stale após um tempo e assume - não trava a noite pra sempre.
    lock = RunLock(Path("data/pipeline.lock"))
    if not lock.acquire():
        logger.warning("Outra execução do pipeline já está em andamento (lock de execução única) - esta rodada aborta.")
        return 0

    # Cache de download do Drive: o scan baixa de novo TODOS os materiais a cada rodada, então nada daqui
    # é reaproveitado. Sem apagar, as pastas se acumulavam (12 GB no Pi, disco a 92%) porque o arquivo
    # sempre estava "recente". Apagar no começo é seguro: só roda depois de pegar o RunLock, então não há outra rodada usando o cache.
    try:
        import shutil
        from config.settings import settings
        shutil.rmtree(Path(settings.storage.temp_dir) / "drive_cache", ignore_errors=True)
    except Exception as e:
        logger.warning(f"Não consegui limpar o cache de download do Drive: {e}")

    new_lessons_found = 0
    succeeded: list = []
    failed: list = []  # list[(nome, motivo)]

    # PIPELINE_ONLY_UCS (opcional, só pra teste manual) restringe a varredura a
    # uma lista específica de UCs, em vez de todas - útil pra não esperar a
    # checagem das outras 11 UCs sem nada pendente. Sem essa env var (caso normal
    # das execuções agendadas), continua olhando AVAILABLE_UCS inteira.
    only_ucs_raw = os.environ.get("PIPELINE_ONLY_UCS", "").strip()
    units_to_scan = (
        [uc.strip() for uc in only_ucs_raw.split(",") if uc.strip()]
        if only_ucs_raw else AVAILABLE_UCS
    )
    if only_ucs_raw:
        logger.info(f"PIPELINE_ONLY_UCS configurado - restringindo a varredura a: {units_to_scan}")

    # Não baixa do Drive o que já foi concluído (a decisão abaixo seria "já processada - pulando" mesmo).
    # Aula SEM_SLIDES continua sendo baixada: o código abaixo refaz a aula se os slides aparecerem depois.
    def _ja_concluida(uc: str, nome: str) -> bool:
        if not db_manager.is_lesson_completed(uc, nome):
            return False
        row = db_manager.get_lesson_status(uc, nome)
        return not (row and (row.get("details") or "").startswith("SEM_SLIDES"))

    if hasattr(drive_sync, "skip_if_done"):
        drive_sync.skip_if_done = _ja_concluida

    for unit_code in units_to_scan:
        lessons = drive_sync.scan_local_lessons(unit_code)
        if not lessons:
            continue

        for lesson in lessons:
            lesson_name = lesson["lesson_title"]

            # Aula feita só com áudio: se os slides entraram na pasta depois, refaz TUDO (notebook novo, com slide + áudio).
            row = db_manager.get_lesson_status(unit_code, lesson_name)
            if (row and row["status"] == "success" and (row.get("details") or "").startswith("SEM_SLIDES")
                    and lesson.get("slide")):
                logger.info(f"[{unit_code}] '{lesson_name}': slides apareceram na pasta - refazendo a aula do zero (slide + áudio).")
                old_nb = row.get("notebook_id")
                if old_nb and old_nb != "N/A" and not notebooklm_client.delete_notebook(old_nb):
                    logger.warning(f"[{unit_code}] '{lesson_name}': não consegui apagar o notebook antigo ({old_nb}); sigo mesmo assim.")
                db_manager.delete_lesson(unit_code, lesson_name)

            if db_manager.is_lesson_completed(unit_code, lesson_name):
                logger.debug(f"[{unit_code}] '{lesson_name}' já processada com sucesso - pulando.")
                continue

            # drive_sync.scan_local_lessons só procura slide/áudio direto dentro da
            # pasta da aula (não recursivamente); pastas com estrutura diferente (ex.:
            # subpastas por caso/tópico) aparecem sem nenhum arquivo detectado. Sem
            # slide nem áudio não há nada pra processar - pula sem desperdiçar uma
            # chamada real ao NotebookLM/Gemini, e sem marcar como concluída (fica
            # disponível pra alguém investigar/reorganizar a pasta manualmente).
            if not lesson.get("slide") and not lesson.get("audio"):
                logger.warning(
                    f"[{unit_code}] '{lesson_name}' não tem slide nem áudio direto na pasta "
                    f"({lesson.get('folder_path')}) - pulando (verifique a estrutura da pasta)."
                )
                continue

            new_lessons_found += 1
            logger.info(f"[{unit_code}] Aula nova detectada: '{lesson_name}' - iniciando processamento...")

            try:
                success = orchestrator.process_lesson(
                    unit_code=unit_code,
                    lesson_name=lesson_name,
                    slide_path=lesson.get("slide"),
                    audio_path=lesson.get("audio"),
                )
            except Exception as e:
                logger.error(f"[{unit_code}] Erro NÃO tratado ao processar '{lesson_name}': {e}")
                success = False

            label = f"[{unit_code}] {lesson_name}"
            if success:
                succeeded.append(label)
                # Notificação de SUCESSO (além das de falha): avisa qual aula foi
                # processada por completo - novo notebook na planilha + flashcards
                # gerados. Funciona em complemento ao alerta de falha; sem
                # NTFY_TOPIC é no-op (send_notification já cuida disso).
                send_notification(
                    title=f"✅ Aula concluída: {lesson_name}",
                    message=f"[{unit_code}] {lesson_name}\nNotebook criado e flashcards gerados com sucesso.",
                    priority="default",
                    tags=["white_check_mark"],
                )
            else:
                status_row = db_manager.get_lesson_status(unit_code, lesson_name)
                reason = (
                    status_row["details"]
                    if status_row and status_row.get("details")
                    else "motivo não registrado (ver log completo acima)"
                )
                failed.append((label, reason))

    # ------------------------------------------------------------------
    # Resumo final - sempre impresso, mesmo se nada tiver dado errado.
    # ------------------------------------------------------------------
    logger.info("-" * 70)
    logger.info(
        f"Execução automática concluída: {new_lessons_found} aula(s) nova(s) encontrada(s), "
        f"{len(succeeded)} processada(s) com sucesso, {len(failed)} falharam."
    )
    for s in succeeded:
        logger.info(f"  OK: {s}")
    for name, reason in failed:
        logger.error(f"  FALHOU: {name} -> {reason}")

    if failed:
        # Aviso bem visível: se TODAS as falhas da noite foram na criação do
        # NotebookLM, é sintoma clássico de autenticação expirada no CLI - que
        # derruba a noite inteira de uma vez e passa despercebido se ninguém olhar.
        notebook_creation_failures = [1 for _, reason in failed if "criação do NotebookLM" in reason]
        if len(notebook_creation_failures) == len(failed):
            logger.error("=" * 70)
            logger.error("⚠️  ALERTA: TODAS as falhas desta execução foram na CRIAÇÃO do NotebookLM.")
            logger.error("⚠️  Isso é sintoma clássico de AUTENTICAÇÃO EXPIRADA no CLI do notebooklm.")
            logger.error("⚠️  Rode 'notebooklm login' manualmente para reautenticar, depois rode")
            logger.error("⚠️  este script de novo para reprocessar as aulas que falharam.")
            logger.error("=" * 70)

        # Alerta por push (ntfy), se configurado. O retorno mais alto é saber de
        # manhã que a noite falhou em vez de descobrir num log enterrado. O caso
        # "todas falharam na criação do NotebookLM" vai com prioridade URGENTE,
        # porque é sintoma clássico de autenticação expirada - que derruba a noite
        # inteira de uma vez e passa despercebido se ninguém olhar.
        if is_configured():
            notify_lines = [f"[{name}] {reason}" for name, reason in failed]
            notify_msg = "\n".join(notify_lines)
            if len(notify_msg) > 900:  # limita pra não mandar um push gigante
                notify_msg = notify_msg[:900] + "\n… (truncado)"

            if len(notebook_creation_failures) == len(failed):
                send_notification(
                    title=f"🚨 Automator: {len(failed)} aula(s), provável sessão expirada",
                    message=notify_msg,
                    priority="urgent",
                    tags=["rotating_light", "warning"],
                )
            else:
                send_notification(
                    title=f"⚠️ Automator: {len(failed)} aula(s) falharam na noite",
                    message=notify_msg,
                    priority="default",
                    tags=["rotating_light"],
                )

    logger.info("=" * 70)

    # Apaga o cache de download do Drive ao terminar (ainda com o lock): a próxima rodada baixa tudo de novo
    # de qualquer jeito, e deixar ~10 GB parados no cartão do Pi até a rodada seguinte só ocupa espaço.
    try:
        import shutil
        from config.settings import settings
        shutil.rmtree(Path(settings.storage.temp_dir) / "drive_cache", ignore_errors=True)
    except Exception as e:
        logger.warning(f"Não consegui limpar o cache de download do Drive ao final: {e}")

    # Libera o lock antes de sair - a próxima execução pode rodar de novo.
    lock.release()
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(run())
