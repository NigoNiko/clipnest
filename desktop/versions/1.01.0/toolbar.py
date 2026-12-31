"""Compact type picker. One transparent popup owns the entire stack and its hit testing."""
from PySide6.QtCore import Qt, Signal, QPoint, QPointF, QRectF, QVariantAnimation, QEasingCurve
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QGuiApplication
from PySide6.QtWidgets import QApplication, QPushButton, QWidget
from localization import tr

TYPES = {
    '': ('所有类型', '#3679d8', '#e8f1ff'),
    'text': ('文本', '#61748a', '#eaf0f5'),
    'markdown': ('Markdown', '#507fa9', '#eaf1f8'),
    'link': ('链接', '#318964', '#e5f3ec'),
    'code': ('代码', '#464a56', '#eceef1'),
    'color': ('颜色', '#9062a5', '#f1ebf5'),
    'image': ('图片', '#b6597d', '#f7e9ef'),
    'files': ('文件', '#a47433', '#f6efdf'),
}
KEYS = tuple(TYPES)


def draw_symbol(p, kind):
    """All paths share an 18px optical box centered on the original circle."""
    def line(*points):
        path = QPainterPath(QPointF(*points[0]))
        for point in points[1:]:
            path.lineTo(*point)
        p.drawPath(path)

    if not kind:
        for x in (-6.5, 2):
            for y in (-6.5, 2):
                p.drawRoundedRect(QRectF(x, y, 4.5, 4.5), 1, 1)
    elif kind == 'text':
        line((-6.5,-6),(6.5,-6))
        line((0,-6),(0,6.5))
    elif kind == 'markdown':
        line((-7,6),(-7,-6),(0,1),(7,-6),(7,6))
    elif kind == 'link':
        p.save()
        p.rotate(-45)
        for _ in range(2):
            path = QPainterPath(QPointF(-1,-4))
            path.lineTo(-5,-4)
            path.cubicTo(-10.3,-4,-10.3,4,-5,4)
            path.lineTo(-1,4)
            p.drawPath(path)
            p.rotate(180)
        line((-4,0),(4,0))
        p.restore()
    elif kind == 'code':
        line((-5,-4.5),(-9,0),(-5,4.5))
        line((5,-4.5),(9,0),(5,4.5))
        line((2,-7),(-2,7))
    elif kind == 'color':
        path = QPainterPath(QPointF(0,-8))
        path.cubicTo(-2,-5,-6,0,-6,2)
        path.cubicTo(-6,10,6,10,6,2)
        path.cubicTo(6,0,2,-5,0,-8)
        p.drawPath(path)
    elif kind == 'image':
        p.drawRoundedRect(QRectF(-7.5,-6.5,15,13),2.4,2.4)
        p.drawEllipse(QPointF(3,-2.5),1.2,1.2)
        line((-7,4),(-2,-1),(1,2),(4,0),(7,3))
    elif kind == 'files':
        line((-6,-8),(1,-8),(6,-3),(6,8),(-6,8),(-6,-8))
        line((1,-8),(1,-3),(6,-3))
        line((-3,1),(3,1))
        line((-3,4), (1,4))
    elif kind == 'settings':
        for y, x in ((-4,-3),(4,3)):
            line((-7.5,y),(x-2.2,y))
            line((x+2.2,y),(7.5,y))
            p.drawEllipse(QPointF(x,y),2.2,2.2)


def button(p, kind, width=34, active=False, hover=False, label=''):
    dark = bool(QApplication.instance().property('dark_mode'))
    ink, bg = QColor('#bbb7c3' if dark else '#807b86'), QColor('#33363c' if dark else '#ffffff')
    edge = QColor('#494b53' if dark else '#e5e0e5')
    if kind != 'settings' and (active or label):
        _, color, pale = TYPES[kind]
        ink = QColor(color)
        bg = QColor(pale)
        if dark:
            ink = QColor('#d0d4df') if kind == 'code' else ink.lighter(165)
            bg = QColor.fromRgbF(*[0.22*v+0.12 for v in QColor(color).getRgbF()[:3]])
        if active:
            edge = ink
    elif hover:
        bg = QColor('#42444c' if dark else '#f7f3f6')
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(QPen(edge, 1))
    p.setBrush(bg)
    p.drawRoundedRect(QRectF(.5,.5,width-1,33),16.5,16.5)
    p.save()
    p.translate(17,17)
    p.setPen(QPen(ink,1.6,Qt.SolidLine,Qt.RoundCap,Qt.RoundJoin))
    p.setBrush(Qt.NoBrush)
    draw_symbol(p, kind)
    p.restore()
    if label and width > 35:
        p.save()
        p.setClipRect(QRectF(34,0,width-40 if width>40 else 0,34))
        p.setPen(ink)
        p.drawText(QRectF(34,0,200,34), Qt.AlignLeft | Qt.AlignVCenter, label)
        p.restore()


class TypePopup(QWidget):
    def __init__(self, anchor):
        super().__init__(anchor, Qt.Popup | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.anchor = anchor
        self.active = -1
        self.animation = QVariantAnimation(self)
        self.animation.setDuration(130)
        self.animation.setEasingCurve(QEasingCurve.OutCubic)
        self.animation.valueChanged.connect(self.update_width)
        self.extra = 0
        self.rise = QVariantAnimation(self)
        self.rise.setDuration(170)
        self.rise.setEasingCurve(QEasingCurve.OutCubic)
        self.rise.setStartValue(0.)
        self.rise.setEndValue(1.)
        self.rise.valueChanged.connect(lambda _: self.update())

    def update_width(self, value):
        self.extra = value
        self.update()

    def open_stack(self):
        center = self.anchor.mapToGlobal(QPoint(0,0))
        screen = QGuiApplication.screenAt(center) or self.anchor.screen()
        area = screen.availableGeometry()
        self.labels = [tr(TYPES[k][0]) for k in KEYS]
        self.widths = [self.fontMetrics().horizontalAdvance(name)+12 for name in self.labels]
        self.pitch = min(42, max(35, (area.height()-42)//len(KEYS)))
        width = 34+max(self.widths)
        height = len(KEYS)*self.pitch
        # Reserve room for the longest translation once. Hover never moves the left edge.
        left = min(center.x(), area.right()-width-4)
        top = center.y()-height
        if top < area.top():
            top = min(center.y()+40, area.bottom()-height+1)
        self.setGeometry(max(area.left(),left), max(area.top(),top), width, height)
        self.animation.stop()
        self.active = -1
        self.extra = 0
        self.show()
        self.setFocus()
        self.rise.start()

    def focus_type(self, i):
        if self.active == i:
            return
        self.animation.stop()
        self.active = i
        self.setCursor(Qt.PointingHandCursor if i >= 0 else Qt.ArrowCursor)
        self.extra = 0
        if i >= 0:
            self.animation.setStartValue(0)
            self.animation.setEndValue(self.widths[i])
            self.animation.start()
            self.setAccessibleName(self.labels[i])
        self.update()

    def hit(self, point):
        i = point.y() // self.pitch
        if 0 <= i < len(KEYS) and point.y() % self.pitch < 34:
            if 0 <= point.x() < 34 + (self.widths[i] if i == self.active else 0):
                return i
        return -1

    def mouseMoveEvent(self, event):
        self.focus_type(self.hit(event.position().toPoint()))

    def leaveEvent(self, event):
        self.focus_type(-1)

    def mousePressEvent(self, event):
        if self.rise.state() == QVariantAnimation.Running:
            self.rise.setCurrentTime(self.rise.duration())
        i = self.hit(event.position().toPoint())
        self.setAttribute(Qt.WA_NoMouseReplay)
        self.hide()
        if i >= 0 and event.button() == Qt.LeftButton:
            self.anchor.select(i)

    def keyPressEvent(self, event):
        key = event.key()
        if key in (Qt.Key_Escape, Qt.Key_Tab):
            self.hide()
        elif key in (Qt.Key_Up, Qt.Key_Down):
            i = self.active if self.active >= 0 else KEYS.index(self.anchor.kind)
            self.focus_type((i + (1 if key == Qt.Key_Down else -1)) % len(KEYS))
        elif key in (Qt.Key_Space, Qt.Key_Enter, Qt.Key_Return) and self.active >= 0:
            self.hide()
            self.anchor.select(self.active)
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        amount = float(self.rise.currentValue() or 0.)
        for i, kind in enumerate(KEYS):
            p.save()
            y = i*self.pitch
            p.translate(0, y+(self.height()-y-34)*(1-amount))
            p.setOpacity(amount)
            button(p,kind,34+(self.extra if self.active==i else 0),self.anchor.kind==kind,
                   label=self.labels[i])
            p.restore()
        p.end()


class ToolbarButton(QPushButton):
    currentIndexChanged = Signal(int)

    def __init__(self, settings=False):
        super().__init__()
        self.kind = 'settings' if settings else ''
        self.setFixedSize(34,34)
        self.setCursor(Qt.PointingHandCursor)
        self.popup = None if settings else TypePopup(self)
        if self.popup:
            self.clicked.connect(self.popup.open_stack)
        self.retranslate()

    def retranslate(self):
        label = tr('设置') if self.kind == 'settings' else tr(TYPES[self.kind][0])
        self.setToolTip(label)
        self.setAccessibleName(label)
        self.update()

    def select(self, i):
        if self.kind != KEYS[i]:
            self.kind = KEYS[i]
            self.retranslate()
            self.currentIndexChanged.emit(i)

    def currentData(self):
        return self.kind

    def hideEvent(self, event):
        if self.popup:
            self.popup.hide()
        super().hideEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        button(p, self.kind, active=self.kind not in ('','settings'), hover=self.underMouse())
        p.end()
