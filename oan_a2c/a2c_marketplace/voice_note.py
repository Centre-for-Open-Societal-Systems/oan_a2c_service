"""The voice note an IVR call can bring with a lead: one MP3 or WAV recording.

Checked on its bytes, not its name or the caller's content type: a file is accepted when
its leading bytes describe audio we take, it is within the size limit, and its extension
fits what it is.
"""

from dataclasses import dataclass

import frappe
from frappe import _

MAX_SIZE_BYTES = 10 * 1024 * 1024
# MIME type (as read from the bytes) -> the extensions its file may carry.
EXTENSIONS_BY_MIME = {
	"audio/mpeg": (".mp3",),
	"audio/wav": (".wav", ".wave"),
	"audio/x-wav": (".wav", ".wave"),
}
STORED_EXTENSION = {"audio/mpeg": ".mp3", "audio/wav": ".wav", "audio/x-wav": ".wav"}


@dataclass(frozen=True, slots=True)
class VoiceNote:
	content: bytes
	mime_type: str


def read_voice_note() -> VoiceNote | None:
	"""The request's recording, checked; None when the request carries no file.

	A request may bring one file. Anything wrong with it refuses the whole request, so a
	call is never recorded without the recording it came with.
	"""
	files = list(frappe.request.files.values()) if frappe.request else []
	if not files:
		return None
	if len(files) > 1:
		frappe.throw(_("Send one voice note per call."), frappe.ValidationError)

	upload = files[0]
	name = (upload.filename or "").lower()
	content = upload.read(MAX_SIZE_BYTES + 1)
	if len(content) > MAX_SIZE_BYTES:
		frappe.throw(
			_("The voice note is over the {0} MB limit.").format(MAX_SIZE_BYTES // (1024 * 1024)),
			frappe.ValidationError,
		)

	import filetype

	kind = filetype.guess(content)
	mime = kind.mime if kind else None
	if mime not in EXTENSIONS_BY_MIME:
		frappe.throw(_("The voice note must be an MP3 or WAV recording."), frappe.ValidationError)
	if name and not name.endswith(EXTENSIONS_BY_MIME[mime]):
		frappe.throw(
			_("The voice note's name does not match its contents ({0}).").format(mime), frappe.ValidationError
		)
	return VoiceNote(content=content, mime_type=mime)


def attach_voice_note(lead: str, voice_note: VoiceNote) -> str:
	"""Store the recording privately on `lead`; returns its file URL (the caller needs write on the lead).

	Named by the system, not the caller, so a crafted file name never reaches the disk.
	"""
	stamp = frappe.utils.now_datetime().strftime("%Y%m%d-%H%M%S")
	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": f"voice-note-{lead}-{stamp}{STORED_EXTENSION[voice_note.mime_type]}",
			"content": voice_note.content,
			"attached_to_doctype": "A2C Lead",
			"attached_to_name": lead,
			"is_private": 1,
		}
	)
	file_doc.insert()
	return file_doc.file_url
