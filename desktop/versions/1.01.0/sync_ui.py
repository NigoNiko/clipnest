"""Sync settings for ClipNest. Login and disk access are always explicit."""
import os
from pathlib import Path
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QPushButton, QLineEdit, QFileDialog, QWidget, QHBoxLayout
from localization import tr


def add_sync_row(dialog, layout):
    sync = dialog.parent_app.sync
    bar = QWidget()
    stack = QHBoxLayout(bar)
    stack.setContentsMargins(0,0,0,0)
    stack.setSpacing(8)
    manage = QPushButton(tr("管理同步…"))
    manage.setObjectName('secondaryAction')
    status = QLabel()
    status.setObjectName('subtle')
    status.setMinimumWidth(145)
    status.setWordWrap(True)
    status.setMaximumWidth(170)
    stack.addWidget(manage)
    stack.addWidget(status)
    def update():
        status.setText(tr(sync.status) + (' · '+sync.last if sync.last and sync.status in ('已同步', '已写入文件夹') else ''))
    sync.statusChanged.connect(update)
    dialog.finished.connect(lambda _: sync.statusChanged.disconnect(update))
    update()
    manage.clicked.connect(lambda: show_sync(dialog, sync))
    dialog.add_settings_row(layout, 'Google Drive', bar)


def show_sync(parent, sync):
    from clipnest import AppDialog, StyledComboBox, app_warning, app_question, QMessageBox
    dialog = AppDialog(parent, tr('双向同步'), 'Google Drive', width=490)
    dialog.setFixedWidth(490)

    def note(text):
        widget = QLabel(tr(text))
        widget.setTextFormat(Qt.PlainText)
        widget.setWordWrap(True)
        widget.setStyleSheet('font-size:12px;')
        dialog.body.addWidget(widget)
        return widget

    note('同步剪贴历史、图片、收藏夹和自定义名称。文件路径和偏好设置仅保留在本机。')
    note('首次连接会合并两端记录。手动删除和清空历史会同步到其他设备，自动到期只清理本机。')
    controls = QWidget()
    from PySide6.QtWidgets import QVBoxLayout
    form = QVBoxLayout(controls)
    form.setContentsMargins(0,0,0,0)
    form.setSpacing(9)
    method = StyledComboBox()
    method.addItem(tr('Google Drive 桌面同步文件夹'), 'folder')
    method.addItem(tr('使用 Google 账号登录'), 'drive')
    form.addWidget(method)
    operation = StyledComboBox()
    operation.addItem(tr('加入已有同步空间'), 'join')
    operation.addItem(tr('创建同步空间（首台设备）'), 'new')
    form.addWidget(operation)
    password = QLineEdit()
    password.setEchoMode(QLineEdit.Password)
    password.setPlaceholderText(tr('同步密码（至少 12 个字符）'))
    password.setAccessibleName(tr('同步密码'))
    form.addWidget(password)
    repeat = QLineEdit()
    repeat.setEchoMode(QLineEdit.Password)
    repeat.setPlaceholderText(tr('再次输入同步密码'))
    form.addWidget(repeat)
    repeat.hide()
    operation.currentIndexChanged.connect(lambda i: repeat.setVisible(i==1))
    dialog.body.addWidget(controls)
    hint = note('内容在本机加密后上传。两台电脑使用同一密码，遗失后无法找回。')
    details = note('')
    details.setObjectName('subtle')
    state = note('')
    state.setStyleSheet('font-size:12px;font-weight:600;')
    disconnect = QPushButton(tr('断开连接'))
    disconnect.setObjectName('danger')
    action = QPushButton()
    action.setObjectName('accent')
    action.setAutoDefault(False)
    disconnect.setAutoDefault(False)
    dialog.footer.addWidget(disconnect)
    dialog.footer.addStretch(1)
    dialog.footer.addWidget(action)

    def refresh():
        connected = bool(sync.settings)
        controls.setVisible(not connected)
        hint.setVisible(not connected)
        disconnect.setVisible(connected)
        disconnect.setEnabled(not sync.busy)
        controls.setEnabled(not sync.busy)
        action.setEnabled(not sync.cancel.is_set() or not sync.busy)
        action.setText(tr('取消同步') if sync.busy else tr('立即同步') if connected else tr('连接'))
        state.setText(tr(sync.status) + (' · '+sync.last if sync.status in ('已同步', '已写入文件夹') else ''))
        if connected:
            details.setText(sync.settings.get('path') or 'Google Drive')
        elif method.currentData() == 'folder':
            details.setText(tr('在两台电脑上选择同一个专用文件夹。请等首台电脑上传完成后再加入。'))
        else:
            details.setText(tr('将通过系统浏览器授权。请先选择桌面应用的 OAuth 配置文件。'))
        dialog.adjustSize()

    def connect():
        if sync.busy:
            sync.stop_current()
            return
        if sync.settings:
            sync.start()
            return
        secret = password.text()
        create = operation.currentData() == 'new'
        if len(secret.strip()) < 12 or (create and secret != repeat.text()):
            state.setText(tr('请检查密码长度和两次输入是否一致。'))
            return
        target = method.currentData()
        if target == 'folder':
            location = QFileDialog.getExistingDirectory(dialog, tr('选择同步文件夹'))
            if location and Path(location).resolve() == sync.shelf.store.path.parent.resolve():
                state.setText(tr('请选择独立的同步文件夹。'))
                return
        else:
            location = os.getenv('CLIPNEST_GOOGLE_CLIENT') or QFileDialog.getOpenFileName(
                dialog, tr('选择 Google 桌面应用配置'), '', 'JSON (*.json)')[0]
        if location:
            password.clear()
            repeat.clear()
            sync.start((target, location, secret, create))

    def unlink():
        if app_question(dialog, tr('断开连接'), tr('停止此设备的同步？本机和云端已有记录都会保留。')) == QMessageBox.Yes:
            try:
                sync.disconnect()
            except OSError:
                app_warning(dialog, tr('断开连接'), tr('无法保存连接'))

    action.clicked.connect(connect)
    disconnect.clicked.connect(unlink)
    method.currentIndexChanged.connect(lambda _: refresh())
    sync.statusChanged.connect(refresh)
    refresh()
    sync.shelf.pairing = True
    try:
        dialog.exec()
    finally:
        sync.shelf.pairing = False
        sync.statusChanged.disconnect(refresh)
        dialog.deleteLater()
